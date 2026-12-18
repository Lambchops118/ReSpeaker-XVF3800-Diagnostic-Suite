# ReSpeaker XVF3800 diagnostics

A standalone Python 3.9+ Tkinter dashboard for the reSpeaker XVF3800 USB 4-Mic Array. It reads the board's vendor control interface and logs telemetry to timestamped JSON Lines files. The optional audio preview displays live USB audio in memory.

## Run on macOS

Connect a board running USB firmware. Use a Python installation with Tkinter and install libusb if needed.

```sh
brew install libusb
python3 dashboard.py
```

The dashboard uses Python's standard library. On Linux, install your distribution's Tkinter and libusb 1.0 runtime packages and make sure your user has USB access to `2886:001a`. Set `XVF_LIBUSB` to the libusb library path if automatic discovery fails. Use `--vid` and `--pid` to select another USB ID.

```sh
python3 dashboard.py --demo
python3 dashboard.py --headless --seconds 60 --log-dir logs
```

The dashboard retries the USB connection after an unplug. Demo mode labels all simulated readings and writes a separate demo log.

## Live audio waveform

Open **Audio waveform**, choose a source, then click **Start preview**. The panel shows the last 250 ms of each USB capture channel and its RMS level in dBFS. Use **Vertical zoom ×10** to see low-level raw samples. The plotted waveform uses the minimum and maximum sample in each interval so it preserves short peaks.

- **Current USB audio** shows the existing channel outputs. Labels reflect the routing read when the preview starts, such as conference audio, speech recognition (ASR), AEC residual, or raw mic number. ASR uses its own fixed gain while the conference path uses automatic gain, so their dBFS values can differ.
- **Raw mic 1–4 → USB 1** temporarily routes the selected microphone to the first capture channel before amplification and voice enhancement. This also affects any other app reading that USB channel during the preview. Stopping the preview or closing the program restores the previous route during normal operation. If the device disconnects before restoration, reconnect it to reload the saved configuration.

The preview requires the PortAudio runtime, installed with `brew install portaudio` on macOS or the equivalent package on Linux. If necessary, set `XVF_PORTAUDIO` to its library path. Allow microphone access for the launching app if macOS asks. The preview opens the reSpeaker input by name. Audio stays in memory until you explicitly start a recording.

With the preview running, click **Record USB 1 + 2** and choose an output folder. Click **Stop and save** to finalize the clip. The app creates a timestamped subfolder containing **usb-1.wav** and **usb-2.wav**, two synchronized mono files at the device sample rate with 32-bit PCM samples. Vertical zoom only affects the display. Stopping the preview or closing the app normally also finalizes an active recording.

The connected board's standard stereo profile exposes two USB capture channels. To inspect all four raw mic streams at once, use a compatible multichannel firmware with those channels routed to raw output and choose **Current USB audio**. [Seeed USB audio routing guide](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/blob/master/python_control/readme.md#usb-six-channel-output-selection)

## Readings

| Dashboard | Firmware command | Display |
| --- | --- | --- |
| Direction of arrival and voice activity | `DOA_VALUE` | Degrees and firmware voice detection flag |
| Echo cancellation convergence | `AEC_AECCONVERGED` | Adapting or converged |
| Acoustic path change | `AEC_AECPATHCHANGE` | Stable or change detected |
| Reverberation time | `AEC_RT60` | Seconds, with readings outside 0.25–0.90 s marked invalid |
| Beam directions | `AEC_AZIMUTH_VALUES` | Beam 1, Beam 2, free-running, and auto-select azimuths in degrees |
| Speech energy | `AEC_SPENERGY_VALUES` | Four beam energies with bars scaled to the largest current value |
| Automatic gain | `PP_AGCGAIN` | Linear multiplier |
| AEC filter coefficients | `SPECIAL_CMD_AEC_FILTER_COEFFS` | Impulse response by tap index |
| Reference delay | `AUDIO_MGR_SYS_DELAY` | Samples |
| I²S activity | `I2S_INACTIVE` | Active for 0 and inactive for 1 |
| DSP idle time | `AEC_CURRENT_IDLE_TIME` | Milliseconds, converted from 10 ns ticks |

The polar plot places firmware 0° at the top and increases clockwise. The quiet-state arrow shows the angle the firmware is reporting. RT60, gain, and DSP idle time each have a rolling 30-second plot.

Use **Capture repeatedly** to log and plot every tap for the selected microphone and far-end reference 0. Capture defaults to off because a snapshot briefly bypasses AEC and occupies the USB polling worker. The app restores the original bypass state after each read, including during normal window close. The default gap between snapshots is five seconds. Use `--filter-mic 1` through `--filter-mic 4` to start capture immediately and `--filter-interval` to set the gap.

## Logs

Each run writes one file under `logs/` by default. Records carry a UTC timestamp and a source of `usb` or `demo`. The logger records connection changes, commands and raw readings, and complete filter snapshots. Sample failures appear in `errors` with a `null` reading. Plot conversions are display-only. Beam angles remain radians and idle time remains 10 ns ticks in the log. Filter records use zero-based `far` and `mic` indices.

Regular commands are polled sequentially at up to 10 samples per second by default. Change the target with `--rate`. USB response time and coefficient reads can reduce the observed rate. The dashboard displays the path of the active log.

Firmware references

- [Seeed XVF3800 Python USB control implementation](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY/blob/master/python_control/xvf_host.py)
- [Seeed USB direction and voice activity example](https://wiki.seeedstudio.com/respeaker_xvf3800_python_sdk/)
- [XMOS XVF3800 user guide and AEC filter workflow](https://www.xmos.com/documentation/XM-014888-PC/pdf/xvf3800_user_guide_v3.2.1.pdf#page=38)
