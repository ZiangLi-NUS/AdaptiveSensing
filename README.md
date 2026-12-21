# AdaptiveSensing

## 1. CloseLoop_Control.py (Python): SQI-based closed-loop pressure control

**Prerequisites:** Python 3.10 or above with bleak, numpy, scipy, matplotlib and xlsxwriter, a computer with Bluetooth, and the ADS fabric device switched
on and advertising over BLE. The code controls the device in real time, so it needs the device and does
not run on stored data.

**Run:** `python CloseLoop_Control.py` (`python CloseLoop_Control.py -h` lists the options, e.g. `--sqi 0.9 1`,
`--pct 95`, `--pmax 140`, `--no-plot`).  Type `help`
in the console or in the Command box of the plot window for the commands; `quit` or Ctrl+C deflates, saves and exits.

**Expected outcome:** a live plot of the IR signal and the pressure, a status line and one line per evaluation in the
console, and a folder `data/session_<start time>/` containing the continuous 100 Hz recording (`segments/*.xlsx`: time,
pressure, target, IR, RED), `sqi_steps.csv` (every evaluation), `sqi_beats.csv` (the SQI of every beat) and
`summary.xlsx`. 

**Tested on:** Python 3.10 MacOS 26

## 2. C-SQI.m (MATLAB): PPG signal quality at different pressures

**Prerequisites:** MATLAB R2019a or above with the Signal Processing Toolbox. Raw data should be in ".csv" format,
one file per pressure level, all files in one folder. Each file needs a header row with the columns `ts_ms`
(time in ms), `ir` and `red` (PPG channels), and the pressure in its file name, e.g. `raw_stream_110mmHg_20261021.csv`.

**Run:** download the code with the demo data; `results = CSQI('demo_data')` runs directly (`CSQI` without input opens
a dialog to choose the data folder). 

**Expected outcome:** three figures: the indices vs pressure (median and interquartile range across windows), the
IR–Red correlation and the composite quality index vs pressure (best pressure marked), and an 8 s example waveform
at each pressure. The figures are saved as PNG in `SQI_results` inside the data folder, together with
`SQI_summary.csv`; the composite index and the best pressure of each channel are printed in the Command Window.
It should take less than 10 s to display the result.

**Tested on:** Matlab 2024b MacOS 26

## License

Academic and non-commercial research use only; see `LICENSE.txt`. Commercial use requires a separate written licence
from the National University of Singapore.
