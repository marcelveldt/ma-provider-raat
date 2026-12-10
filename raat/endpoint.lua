-- Music Assistant RAAT endpoint script: plays PCM pushed by the server over session messages.
--
-- Server -> endpoint
--   type 1: text command:
--     "select_source", "setup <rate> <bits> <channels>", "start [<stream_sample>]",
--     "start_at <stream_sample> <local_time_ns>", "pause", "flush", "volume <value>",
--     "mute <0|1>", "status <json>", "clock <id>", "formats", "teardown"
--   type 2: audio: int64 BE stream sample index, followed by interleaved little-endian PCM
--   type 3: artwork: "<mime> " followed by the image bytes
-- Endpoint -> server
--   type 1: JSON event; "stats" every 200 ms carries the play head in stream samples

local uv = require("luv")

-- the extra time on top of the output delay that a start gets to reach the output
local START_MARGIN_NS = 20000000
-- the seconds of audio the stream holds ahead of the play head
local STREAM_SECONDS = 20

local function json(v, seen)
  local t = type(v)
  if t == "nil" then return "null"
  elseif t == "boolean" then return tostring(v)
  elseif t == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return "null" end
    if math.type(v) == "integer" then return string.format("%d", v) end
    return string.format("%.17g", v)
  elseif t == "string" then
    return '"' .. (v:gsub('[%c"\\]', function(c) return string.format("\\u%04x", c:byte()) end)) .. '"'
  elseif t == "table" then
    seen = seen or {}
    if seen[v] then return '"<cycle>"' end
    seen[v] = true
    local parts = {}
    if #v > 0 then
      for i = 1, #v do parts[#parts + 1] = json(v[i], seen) end
      seen[v] = nil
      return "[" .. table.concat(parts, ",") .. "]"
    end
    for k, val in pairs(v) do parts[#parts + 1] = json(tostring(k), seen) .. ":" .. json(val, seen) end
    seen[v] = nil
    return "{" .. table.concat(parts, ",") .. "}"
  end
  return json("<" .. t .. ">")
end

local function emit(obj)
  raat.session.send_message(1, json(obj))
end

local state = {
  token = nil,
  stream = nil,
  format = nil,
  frame_bytes = 0,
  stats_timer = nil,
  -- set while playing: the stream sample that plays at start_time (in get_local_time ns)
  start_sample = nil,
  start_time = nil,
  -- the stream sample the play head rests on while not playing
  paused_sample = 0,
  -- the stream sample after the last audio written
  write_end = 0,
}

local function play_head()
  if state.start_time == nil then return state.paused_sample end
  local elapsed = raat.output.get_local_time(state.token) - state.start_time
  if elapsed < 0 then return state.start_sample end
  return state.start_sample + elapsed * state.format.sample_rate // 1000000000
end

local function stop_stats_timer()
  if state.stats_timer then
    state.stats_timer:stop()
    state.stats_timer:close()
    state.stats_timer = nil
  end
end

local function start_stats_timer()
  stop_stats_timer()
  state.stats_timer = uv.new_timer()
  state.stats_timer:start(200, 200, function()
    local ok, err = pcall(function()
      emit({ evt = "stats", play_head = play_head(), playing = state.start_time ~= nil })
    end)
    if not ok then emit({ evt = "error", where = "stats", msg = tostring(err) }) end
  end)
end

local function halt()
  if state.start_time ~= nil then
    state.paused_sample = play_head()
    raat.output.stop(state.token)
    state.start_time = nil
    state.start_sample = nil
  end
end

local function teardown()
  stop_stats_timer()
  if state.token then
    pcall(halt)
    pcall(raat.output.teardown, state.token)
  end
  state.token = nil
  state.stream = nil
end

local function volume_state()
  local ok, value = pcall(function() return raat.volume.state end)
  if ok then return value end
  return nil
end

-- returns false with the error when the device refuses the start
local function start(from, at)
  local ok, err = pcall(raat.output.start, state.token, at, from, state.stream)
  if not ok then return false, tostring(err) end
  state.start_sample = from
  state.start_time = at
  return true
end

local commands = {}

function commands.select_source()
  raat.source_selection.request_source(function(...)
    emit({ evt = "source", args = table.pack(...), state = raat.source_selection.state })
  end)
end

function commands.setup(rate, bits, channels)
  local format = {
    sample_type = "pcm",
    sample_subtype = "none",
    sample_rate = math.tointeger(tonumber(rate)),
    bits_per_sample = math.tointeger(tonumber(bits)),
    channels = math.tointeger(tonumber(channels)),
  }
  teardown()
  raat.output.setup(format, {
    on_setup = function(ok, token_or_err)
      if ok then
        state.token = token_or_err
        state.format = format
        state.frame_bytes = format.channels * format.bits_per_sample // 8
        state.stream = stream.new(format, format.sample_rate * STREAM_SECONDS)
        state.paused_sample = 0
        state.write_end = 0
        start_stats_timer()
        emit({ evt = "setup", ok = true, delay = raat.output.get_output_delay(state.token) })
      else
        emit({ evt = "setup", ok = false, err = tostring(token_or_err) })
      end
    end,
    on_output_lost = function(reason)
      emit({ evt = "output_lost", reason = reason })
      teardown()
    end,
  })
end

function commands.start(sample)
  halt()
  local now = raat.output.get_local_time(state.token)
  local at = now + (raat.output.get_output_delay(state.token) or 0) + START_MARGIN_NS
  local from = math.tointeger(tonumber(sample)) or state.paused_sample
  local ok, err = start(from, at)
  emit({ evt = "started", ok = ok, err = err, sample = from, start_time = at, local_time = now })
end

function commands.start_at(sample, at)
  halt()
  local now = raat.output.get_local_time(state.token)
  local from = math.tointeger(tonumber(sample))
  local when = math.tointeger(tonumber(at))
  local ok, err = start(from, when)
  emit({ evt = "started", ok = ok, err = err, sample = from, start_time = when, local_time = now })
end

function commands.pause()
  halt()
  emit({ evt = "paused", sample = state.paused_sample })
end

function commands.flush()
  halt()
  -- the next start goes on after all audio written: the device hangs when it plays on
  -- from rewritten samples into older ones
  state.paused_sample = math.max(state.paused_sample, state.write_end)
  emit({ evt = "flushed", sample = state.paused_sample })
end

function commands.volume(value)
  raat.volume.set_volume(tonumber(value))
  emit({ evt = "volume_set", value = tonumber(value) })
end

function commands.mute(flag)
  raat.volume.set_mute(flag == "1")
  emit({ evt = "mute_set", value = flag == "1" })
end

function commands.clock(id)
  emit({ evt = "clock", id = id, local_time = raat.output.get_local_time(state.token) })
end

function commands.formats()
  local list = {}
  for _, f in pairs(raat.output.supported_formats or {}) do
    if f.sample_type == "pcm" then
      list[#list + 1] = { f.sample_rate, f.bits_per_sample, f.channels }
    end
  end
  emit({ evt = "formats", list = list })
end

function commands.teardown()
  teardown()
  emit({ evt = "torn_down" })
end

local function on_audio(body)
  if not state.stream then return end
  local sample = string.unpack(">i8", body)
  local pcm = body:sub(9)
  local frames = #pcm // state.frame_bytes
  -- the output can be gone already; its loss is reported on its own
  local ok, head = pcall(play_head)
  if not ok then return end
  -- audio beyond what the stream holds would overwrite audio still to play
  if sample + frames > head + state.format.sample_rate * STREAM_SECONDS then
    error("audio at sample " .. sample .. " is beyond the stream")
  end
  state.stream:write_chmap(sample, 0.0, 0.0, buffer.new(pcm), frames, -1)
  state.write_end = math.max(state.write_end, sample + frames)
end

local function on_artwork(body)
  local mime, image = body:match("^(%S+) (.*)$")
  if not pcall(raat.transport.update_artwork, mime, image) then
    raat.transport.update_artwork(mime, buffer.new(image))
  end
end

table.insert(raat.session.message_handlers, function(mtype, body)
  if type(body) ~= "string" then body = body:get_string(0, body:length()) end
  local ok, err = pcall(function()
    if mtype == 2 then
      on_audio(body)
    elseif mtype == 3 then
      on_artwork(body)
    elseif body:sub(1, 7) == "status " then
      raat.transport.update_status(body:sub(8))
    else
      local args = {}
      for word in body:gmatch("%S+") do args[#args + 1] = word end
      local fn = commands[args[1]]
      if not fn then error("unknown command " .. tostring(args[1])) end
      fn(table.unpack(args, 2))
    end
  end)
  if not ok then emit({ evt = "error", where = "message " .. mtype, msg = tostring(err) }) end
end)

table.insert(raat.volume.state_change_handlers, function()
  emit({ evt = "volume", state = raat.volume.state })
end)

table.insert(raat.source_selection.state_change_handlers, function()
  emit({ evt = "source_state", state = raat.source_selection.state })
end)

table.insert(raat.transport.control_handlers, function(...)
  emit({ evt = "control", args = table.pack(...) })
end)

table.insert(raat.session.shutdown_handlers, function()
  teardown()
end)

raat.log.info("music assistant script loaded")
emit({ evt = "loaded", volume = volume_state() })
