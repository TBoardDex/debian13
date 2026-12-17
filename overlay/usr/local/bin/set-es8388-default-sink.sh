#!/bin/sh

# Wait for PipeWire/PulseAudio to expose the ES8388 sink, then make it default.
find_pactl_sink() {
	pactl list short sinks 2>/dev/null | grep -i es8388 | head -n 1 | awk '{print $2}'
}

for i in $(seq 1 30); do
	if command -v pactl >/dev/null 2>&1; then
		sink=$(find_pactl_sink)
		if [ -n "$sink" ]; then
			pactl set-default-sink "$sink"
			pactl set-sink-mute "$sink" 0
			pactl set-sink-volume "$sink" 80%
			# Device-restore may override the first attempt.
			sleep 3
			pactl set-default-sink "$sink" 2>/dev/null || true
			for input in $(pactl list short sink-inputs 2>/dev/null | awk '{print $1}'); do
				pactl move-sink-input "$input" "$sink" 2>/dev/null || true
			done
			exit 0
		fi
	elif command -v wpctl >/dev/null 2>&1; then
		id=$(wpctl status 2>/dev/null | grep -i es8388 | sed -n 's/^[[:space:]]*\([0-9][0-9]*\)\..*/\1/p' | head -n 1)
		if [ -n "$id" ]; then
			wpctl set-default "$id"
			sleep 3
			wpctl set-default "$id" 2>/dev/null || true
			exit 0
		fi
	fi
	sleep 1
done

exit 0
