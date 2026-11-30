-- VidShell Visual Trim & Multi-Segment Marker for MPV
local mp = require("mp")
local utils = require("mp.utils")

local output_json = mp.get_opt("vidshell-out") or ""
local total_files = tonumber(mp.get_opt("vidshell-total")) or 1

local current_in = nil
local current_out = nil
local saved_segments = {} -- keyed by full file path: { {start=..., stop=...}, ... }
local status_msg = ""
local status_timer = nil

local function format_time(sec)
    if not sec or sec < 0 then return "--:--:--.---" end
    local h = math.floor(sec / 3600)
    local m = math.floor((sec % 3600) / 60)
    local s = sec % 60
    return string.format("%02d:%02d:%06.3f", h, m, s)
end

local function set_status(msg)
    status_msg = msg
    if status_timer then status_timer:kill() end
    status_timer = mp.add_timeout(3.0, function()
        status_msg = ""
        render_hud()
    end)
end

local function save_to_disk()
    if output_json == "" then return end
    local json_str, err = utils.format_json(saved_segments)
    if json_str then
        local f = io.open(output_json, "w")
        if f then
            f:write(json_str)
            f:close()
        end
    end
end

function render_hud()
    local path = mp.get_property("path") or ""
    local fname = mp.get_property("filename") or "Unknown"
    local pos_idx = (mp.get_property_number("playlist-pos") or 0) + 1
    local time_pos = mp.get_property_number("time-pos") or 0
    local frame_num = mp.get_property_number("estimated-frame-number") or 0
    local pic_type = mp.get_property("video-frame-info/picture-type") or "?"

    local frame_tag = pic_type
    if pic_type == "I" then
        frame_tag = "{\\c&H00FF00&}[I-FRAME ✓ Safe Lossless Cut]{\\c&HFFFFFF&}"
    elseif pic_type == "P" or pic_type == "B" then
        frame_tag = "{\\c&H00D7FF&}[" .. pic_type .. "-FRAME]{\\c&HFFFFFF&}"
    end

    local file_segs = saved_segments[path] or {}
    local in_str = current_in and format_time(current_in) or "(Press [I])"
    local out_str = current_out and format_time(current_out) or "(Press [O])"

    local ass = mp.get_property_osd("osd-ass-cc/0")
    local lines = {
        ass .. "{\\fs16\\bord1.5\\shad1\\c&HFFFF00&}[File " .. pos_idx .. " / " .. total_files .. "] " .. fname .. "{\\c&HFFFFFF&}",
        "Time: {\\b1}" .. format_time(time_pos) .. "{\\b0}   |   Frame: #" .. frame_num .. "  " .. frame_tag,
        "Active Mark:  IN = {\\c&H00FF00&}" .. in_str .. "{\\c&HFFFFFF&}   |   OUT = {\\c&H55AAFF&}" .. out_str .. "{\\c&HFFFFFF&}",
        "Saved Segments for this video: {\\b1}" .. #file_segs .. "{\\b0}",
    }

    if status_msg ~= "" then
        table.insert(lines, "{\\c&H00FFFF&}>> " .. status_msg .. "{\\c&HFFFFFF&}")
    end

    table.insert(lines, "{\\fs13\\c&HCCCCCC&}[I] In  [O] Out  [Enter] Save Seg  [U] Undo  [N] Next File  [P] Prev File  [Esc] Done")
    mp.osd_message(table.concat(lines, "\n"), 9999)
end

mp.register_event("file-loaded", function()
    current_in = nil
    current_out = nil
    render_hud()
end)

mp.observe_property("time-pos", "number", function()
    render_hud()
end)

mp.add_forced_key_binding("i", "vidshell-mark-in", function()
    local t = mp.get_property_number("time-pos")
    if t then
        current_in = t
        set_status("IN point set to " .. format_time(t))
        render_hud()
    end
end)

mp.add_forced_key_binding("o", "vidshell-mark-out", function()
    local t = mp.get_property_number("time-pos")
    if t then
        current_out = t
        set_status("OUT point set to " .. format_time(t))
        render_hud()
    end
end)

local function commit_segment()
    local path = mp.get_property("path")
    if not path then return end
    if not current_in or not current_out then
        set_status("Mark both [I] In and [O] Out first!")
        render_hud()
        return
    end
    if current_out <= current_in then
        set_status("Error: OUT time must be greater than IN time!")
        render_hud()
        return
    end

    saved_segments[path] = saved_segments[path] or {}
    table.insert(saved_segments[path], {
        start = math.floor(current_in * 1000) / 1000,
        stop = math.floor(current_out * 1000) / 1000
    })
    save_to_disk()

    local count = #saved_segments[path]
    set_status("Segment #" .. count .. " saved! (" .. format_time(current_in) .. " -> " .. format_time(current_out) .. ")")
    current_in = nil
    current_out = nil
    render_hud()
end

mp.add_forced_key_binding("ENTER", "vidshell-save-seg-enter", commit_segment)
mp.add_forced_key_binding("a", "vidshell-save-seg-a", commit_segment)

mp.add_forced_key_binding("u", "vidshell-undo-seg", function()
    local path = mp.get_property("path")
    if path and saved_segments[path] and #saved_segments[path] > 0 then
        table.remove(saved_segments[path])
        save_to_disk()
        set_status("Removed last saved segment for this video.")
    else
        current_in = nil
        current_out = nil
        set_status("Cleared active marks.")
    end
    render_hud()
end)

mp.add_forced_key_binding("n", "vidshell-next-file", function()
    local pos = mp.get_property_number("playlist-pos") or 0
    local count = mp.get_property_number("playlist-count") or 1
    if pos + 1 < count then
        mp.command("playlist-next")
    else
        set_status("Already on the last video! Press [Esc] when finished.")
        render_hud()
    end
end)

mp.add_forced_key_binding("p", "vidshell-prev-file", function()
    local pos = mp.get_property_number("playlist-pos") or 0
    if pos > 0 then
        mp.command("playlist-prev")
    else
        set_status("Already on the first video!")
        render_hud()
    end
end)