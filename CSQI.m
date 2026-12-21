function results = CSQI(dataDir)
%   Requires: Signal Processing Toolbox (butter, filtfilt).

if exist('OCTAVE_VERSION', 'builtin'), pkg load signal; end
if nargin < 1 || isempty(dataDir)
    dataDir = uigetdir(pwd, 'Choose PPG data folder');
    if isequal(dataDir, 0), return; end
end

%% ===================== Settings =====================
cfg.channels   = {'ir', 'red'};   % channels to analyse (CSV column names)
cfg.invert     = true;            % reflective PPG falls as blood volume rises; invert so systolic peaks point up
cfg.trimSec    = 3;               % seconds trimmed at the start and end of each file (filter edges / pressure settling)
cfg.winSec     = 10;              % analysis window length (s)
cfg.stepSec    = 5;               % window step (s)
cfg.bpDetect   = [0.6 3];         % band-pass for peak detection / periodicity (Hz)
cfg.bpMorph    = [0.5 8];         % band-pass for morphology / spectral indices (Hz); keeps the dicrotic notch and harmonics
cfg.filtOrder  = 3;               % Butterworth order (zero phase with filtfilt, effectively twice the order)
cfg.hrRange    = [40 180] / 60;   % plausible heart-rate range (Hz)
cfg.snrHalfBW  = 0.15;            % half bandwidth around the fundamental / harmonics for the SNR (Hz)
cfg.nHarm      = 3;               % number of harmonics counted in the SNR (incl. the fundamental)
cfg.useMeasuredPressure = false;  % true = x axis from the mean pressure_eng in the CSV instead of the file name
cfg.exampleSec = 8;               % seconds shown per pressure in the waveform example figure
cfg.errorBar   = 'iqr';           % error bars: 'iqr' = median + quartiles (Q1–Q3); 'std' = mean ± SD
cfg.saveDir    = fullfile(dataDir, 'SQI_results');

metricNames = {'PI', 'SNR', 'SpEn', 'Skew', 'Kurt', 'TmplR', 'ACF', 'IBICV', 'HRerr'};
metricLabel = {'Perfusion Index PI (%)', 'Spectral SNR (dB)', 'Normalized Spectral Entropy', ...
               'Skewness', 'Kurtosis', 'Template Correlation', ...
               'Autocorrelation Peak', 'IBI Coefficient of Variation (%)', 'HR Discrepancy (bpm)'};
metricDir   = [ +1, +1, -1, 0, 0, +1, +1, -1, -1 ];   % 0 = not included in the composite index
nM = numel(metricNames);
nC = numel(cfg.channels);

%% ===================== Find the files and sort by pressure =====================
files = dir(fullfile(dataDir, '*mmHg*.csv'));
if isempty(files), error('Could not find *mmHg*.csv in %s', dataDir); end
pNominal = nan(numel(files), 1);
for k = 1:numel(files)
    tok = regexp(files(k).name, '(\d+(?:\.\d+)?)\s*mmHg', 'tokens', 'once');
    if ~isempty(tok), pNominal(k) = str2double(tok{1}); end
end
files = files(~isnan(pNominal));  pNominal = pNominal(~isnan(pNominal));
[pNominal, order] = sort(pNominal);  files = files(order);
nF = numel(files);

%% ===================== Compute file by file =====================
winVals   = cell(nF, nC);      % per file / channel: windows × indices
xcorrVals = cell(nF, 1);       % IR-Red correlation (per window)
pMeasured = nan(nF, 1);
fsAll     = nan(nF, 1);
hrSpec    = nan(nF, nC);
example   = cell(nF, 1);

for k = 1:nF
    fpath = fullfile(dataDir, files(k).name);
    [hdr, M] = readCsv(fpath);
    ts = getCol(M, hdr, 'ts_ms');
    fs = 1000 / median(diff(ts));
    fsAll(k) = fs;
    gaps = find(diff(ts) > 1.5 * median(diff(ts)));
    if ~isempty(gaps)
        warning('%s: There are %d interrupts, may affect result', files(k).name, numel(gaps));
    end
    if any(strcmpi(hdr, 'pressure_eng'))
        pMeasured(k) = mean(getCol(M, hdr, 'pressure_eng'));
    end

    [bD, aD] = butter(cfg.filtOrder, cfg.bpDetect / (fs/2));
    [bM, aM] = butter(cfg.filtOrder, cfg.bpMorph  / (fs/2));

    n    = numel(ts);
    keep = (1 + round(cfg.trimSec*fs)) : (n - round(cfg.trimSec*fs));
    win  = round(cfg.winSec * fs);
    step = round(cfg.stepSec * fs);
    nK   = numel(keep);
    if nK < win, starts = 1; win = nK; else, starts = 1:step:(nK - win + 1); end

    yDall = zeros(nK, nC);
    for c = 1:nC
        raw = getCol(M, hdr, cfg.channels{c});
        sgn = 1; if cfg.invert, sgn = -1; end
        x   = sgn * (raw - mean(raw));
        yD  = filtfilt(bD, aD, x);   yD = yD(keep);
        yM  = filtfilt(bM, aM, x);   yM = yM(keep);
        rawK = raw(keep);
        yDall(:, c) = yD;

        V = nan(numel(starts), nM);
        for w = 1:numel(starts)
            idx = starts(w) : starts(w) + win - 1;
            V(w, :) = windowSQI(rawK(idx), yD(idx), yM(idx), fs, cfg);
        end
        winVals{k, c} = V;
        [~, f0] = spectrumSNR(yM, fs, cfg);
        hrSpec(k, c) = 60 * f0;
    end

    if nC >= 2
        R = nan(numel(starts), 1);
        for w = 1:numel(starts)
            idx  = starts(w) : starts(w) + win - 1;
            R(w) = pearson(yDall(idx, 1), yDall(idx, 2));
        end
        xcorrVals{k} = R;
    end

    mid = round(nK/2);  half = round(cfg.exampleSec*fs/2);
    ex  = max(1, mid-half) : min(nK, mid+half);
    example{k} = struct('t', (0:numel(ex)-1)'/fs, 'y', yDall(ex, 1));
    fprintf('[%2d/%d] %-45s  %5.1f mmHg  fs=%.0f Hz  %d window\n', ...
        k, nF, files(k).name, pNominal(k), fs, numel(starts));
end

if cfg.useMeasuredPressure && all(~isnan(pMeasured)) && any(pMeasured ~= 0)
    P = pMeasured;  xLab = 'Measured Pressure (pressure\_eng)';
else
    P = pNominal;   xLab = 'Pressure (mmHg)';
end

%% ===================== Summary (median/quartiles + mean/SD, all across windows) =====================
med = nan(nF, nM, nC);  q1 = med;  q3 = med;  mu = med;  sd = med;  nWin = med;
for k = 1:nF
    for c = 1:nC
        V = winVals{k, c};
        for m = 1:nM
            [med(k,m,c), q1(k,m,c), q3(k,m,c)] = robustStats(V(:, m));
            [mu(k,m,c), sd(k,m,c), nWin(k,m,c)] = meanStd(V(:, m));
        end
    end
end
xMed = nan(nF,1); xQ1 = xMed; xQ3 = xMed; xMu = xMed; xSd = xMed; xN = xMed;
for k = 1:nF
    if ~isempty(xcorrVals{k})
        [xMed(k), xQ1(k), xQ3(k)] = robustStats(xcorrVals{k});
        [xMu(k), xSd(k), xN(k)]   = meanStd(xcorrVals{k});
    end
end

% Composite quality index: min-max normalize every directional index across all pressures
% (0 = worst, 1 = best), then average
score = nan(nF, nC);
for c = 1:nC
    S = [];
    for m = find(metricDir ~= 0)
        S = [S, normalize01(med(:, m, c), metricDir(m))]; %#ok<AGROW>
    end
    if nC >= 2, S = [S, normalize01(xMed, +1)]; end %#ok<AGROW>
    score(:, c) = mean(S, 2, 'omitnan');
end

%% ===================== Figures =====================
if ~exist(cfg.saveDir, 'dir'), mkdir(cfg.saveDir); end
% error bar data: centre, lower error, upper error
if strcmpi(cfg.errorBar, 'std')
    ctr = mu;   eLo = sd;         eHi = sd;          ebNote = 'mean \pm SD across windows';
    xCtr = xMu; xLo = xSd;        xHi = xSd;
else
    ctr = med;  eLo = med - q1;   eHi = q3 - med;    ebNote = 'median, IQR (Q1-Q3) across windows';
    xCtr = xMed; xLo = xMed - xQ1; xHi = xQ3 - xMed;
end
colors  = [0.00 0.45 0.74; 0.85 0.33 0.10];
markers = {'o', 's'};
chName  = upper(cfg.channels);

% Figure 1: the 9 single-channel indices
f1 = figure('Name', 'SQI vs Pressure', 'Color', 'w', 'Position', [60 60 1300 900]);
for m = 1:nM
    subplot(3, 3, m); hold on; box on; grid on;
    for c = 1:nC
        h = errorbar(P, ctr(:,m,c), eLo(:,m,c), eHi(:,m,c), ['-' markers{c}]);
        set(h, 'Color', colors(c,:), 'MarkerFaceColor', colors(c,:), 'LineWidth', 1.3, 'MarkerSize', 5);
    end
    arrow = '';
    if metricDir(m) > 0, arrow = '  (higher = better)'; elseif metricDir(m) < 0, arrow = '  (lower = better)'; end
    title([metricLabel{m}, arrow]);
    xlabel(xLab); xlim(padRange(P));
    if m == 1, legend(chName, 'Location', 'best'); end
end
annotation(f1, 'textbox', [0 0.965 1 0.035], 'String', ['Error bars: ', ebNote], ...
    'EdgeColor', 'none', 'HorizontalAlignment', 'center', 'FontSize', 9);
saveFig(f1, fullfile(cfg.saveDir, 'SQI_vs_pressure.png'));

% Figure 2: IR-Red correlation + composite quality index
f2 = figure('Name', 'Cross-channel & composite', 'Color', 'w', 'Position', [80 80 1100 420]);
subplot(1, 2, 1); hold on; box on; grid on;
if nC >= 2
    h = errorbar(P, xCtr, xLo, xHi, '-o');
    set(h, 'Color', [0.3 0.3 0.3], 'MarkerFaceColor', [0.3 0.3 0.3], 'LineWidth', 1.3, 'MarkerSize', 5);
end
title('IR-Red Correlation  (higher = better)'); xlabel(xLab); xlim(padRange(P)); ylim([-0.1 1.05]);
subplot(1, 2, 2); hold on; box on; grid on;
hL = zeros(1, nC);
for c = 1:nC
    hL(c) = plot(P, score(:,c), ['-' markers{c}], 'Color', colors(c,:), ...
        'MarkerFaceColor', colors(c,:), 'LineWidth', 1.5, 'MarkerSize', 6);
    [~, ib] = max(score(:,c));
    plot(P(ib), score(ib,c), 'p', 'MarkerSize', 16, 'Color', colors(c,:), 'MarkerFaceColor', 'y');
end
legend(hL, chName, 'Location', 'best');
title('Composite Quality Index (0-1, star = best pressure)'); xlabel(xLab); xlim(padRange(P)); ylim([0 1.05]);
saveFig(f2, fullfile(cfg.saveDir, 'composite_vs_pressure.png'));

% Figure 3: example waveforms at each pressure (same y range, so amplitudes can be compared directly)
f3 = figure('Name', 'Waveform examples', 'Color', 'w', 'Position', [100 40 1200 950]);
nCol = 2;  nRow = ceil(nF / nCol);
yl = 0;
for k = 1:nF, yl = max(yl, max(abs(example{k}.y))); end
for k = 1:nF
    subplot(nRow, nCol, k);
    plot(example{k}.t, example{k}.y, 'Color', colors(1,:), 'LineWidth', 0.9);
    ylim([-yl yl] * 1.05); xlim([0 cfg.exampleSec]); grid on;
    title(sprintf('%g mmHg   (%s, %.1f-%.1f Hz)', pNominal(k), chName{1}, cfg.bpDetect));
    if k > nF - nCol, xlabel('Time (s)'); end
end
saveFig(f3, fullfile(cfg.saveDir, 'waveform_examples.png'));

%% ===================== Output table =====================
% For every index write mean / std / median / Q1 / Q3 (statistics across the windows at that
% pressure); n_windows = number of valid windows
statNames = {'mean', 'std', 'median', 'Q1', 'Q3'};
csvOut = fullfile(cfg.saveDir, 'SQI_summary.csv');
fid = fopen(csvOut, 'w');
fprintf(fid, 'file,pressure_nominal_mmHg,pressure_eng_mean,fs_Hz,n_windows');
for c = 1:nC
    fprintf(fid, ',%s_HR_bpm', chName{c});
    for m = 1:nM
        for iS = 1:numel(statNames), fprintf(fid, ',%s_%s_%s', chName{c}, metricNames{m}, statNames{iS}); end
    end
    fprintf(fid, ',%s_Score', chName{c});
end
if nC >= 2
    for iS = 1:numel(statNames), fprintf(fid, ',IRRedR_%s', statNames{iS}); end
end
fprintf(fid, '\n');
for k = 1:nF
    fprintf(fid, '%s,%g,%.3f,%.1f,%d', files(k).name, pNominal(k), pMeasured(k), fsAll(k), size(winVals{k,1}, 1));
    for c = 1:nC
        fprintf(fid, ',%.2f', hrSpec(k,c));
        for m = 1:nM
            fprintf(fid, ',%.4f', [mu(k,m,c), sd(k,m,c), med(k,m,c), q1(k,m,c), q3(k,m,c)]);
        end
        fprintf(fid, ',%.4f', score(k,c));
    end
    if nC >= 2, fprintf(fid, ',%.4f', [xMu(k), xSd(k), xMed(k), xQ1(k), xQ3(k)]); end
    fprintf(fid, '\n');
end
fclose(fid);

fprintf('\n===== CSQI =====\n');
fprintf('%10s', 'mmHg'); fprintf('%10s', chName{:}); fprintf('\n');
for k = 1:nF
    fprintf('%10g', pNominal(k)); fprintf('%10.3f', score(k,:)); fprintf('\n');
end
for c = 1:nC
    [~, ib] = max(score(:,c));
    fprintf('%s channel best pressure: %g mmHg\n', chName{c}, P(ib));
end
fprintf('Results saved to: %s\n', cfg.saveDir);

results = struct('pressure', P, 'pressureNominal', pNominal, 'pressureMeasured', pMeasured, ...
    'files', {{files.name}}, 'channels', {cfg.channels}, 'metricNames', {metricNames}, ...
    'median', med, 'q1', q1, 'q3', q3, 'mean', mu, 'std', sd, 'nValid', nWin, ...
    'irRedCorr', xMed, 'irRedCorrQ1', xQ1, 'irRedCorrQ3', xQ3, 'irRedCorrMean', xMu, 'irRedCorrStd', xSd, ...
    'score', score, ...
    'hrSpec', hrSpec, 'windowValues', {winVals}, 'cfg', cfg);
end


%% ======================================================================
%%                          SQIs of one window
%% ======================================================================
function v = windowSQI(raw, yD, yM, fs, cfg)
v = nan(1, 9);

% 1) Perfusion index PI: robust peak-to-peak (5th–95th percentile) / DC
ac   = prctileSimple(yM, 95) - prctileSimple(yM, 5);
v(1) = 100 * ac / abs(mean(raw));

% 2) spectral SNR; 3) spectral entropy
[v(2), f0, v(3)] = spectrumSNR(yM, fs, cfg);

% 4) skewness; 5) kurtosis (normal distribution = 3)
z    = (yM - mean(yM)) / std(yM, 1);
v(4) = mean(z.^3);
v(5) = mean(z.^4);

% 7) autocorrelation: highest local maximum within the lags of the plausible heart-rate range
[v(7), T0] = acfPeak(yD, fs, cfg);
if isnan(T0), T0 = 1 / f0; end

% peak detection (minimum distance = 0.6 period)
pk = detectPeaks(yD, round(0.6 * T0 * fs));

% 6) template correlation
L1 = round(0.35 * T0 * fs);  L2 = round(0.65 * T0 * fs);
pkT = pk(pk - L1 >= 1 & pk + L2 <= numel(yM));
if numel(pkT) >= 3
    B = zeros(numel(pkT), L1 + L2 + 1);
    for i = 1:numel(pkT), B(i, :) = yM(pkT(i) - L1 : pkT(i) + L2); end
    tmpl = mean(B, 1);
    r = zeros(numel(pkT), 1);
    for i = 1:numel(pkT), r(i) = pearson(B(i,:)', tmpl'); end
    v(6) = mean(r);
end

% 8) IBI coefficient of variation; 9) difference between peak-based and spectral HR
if numel(pk) >= 3
    ibi  = diff(pk) / fs;
    v(8) = 100 * std(ibi) / mean(ibi);
    v(9) = abs(60 / mean(ibi) - 60 * f0);
end
end


function [snrDb, f0, spEn] = spectrumSNR(y, fs, cfg)
% Hann-windowed, zero-padded periodogram;
% SNR = power within ±BW of the fundamental and harmonics / remaining in-band power
y = y(:) - mean(y);
N = numel(y);
w = 0.5 - 0.5 * cos(2*pi*(0:N-1)' / (N-1));
nfft = 2^nextpow2(8 * N);
X = fft(y .* w, nfft);
P = abs(X(1:nfft/2+1)).^2;
f = (0:nfft/2)' * fs / nfft;

inHR = f >= cfg.hrRange(1) & f <= cfg.hrRange(2);
fHR = f(inHR);  [~, i0] = max(P(inHR));  f0 = fHR(i0);

band = f >= cfg.bpMorph(1) & f <= cfg.bpMorph(2);
sig  = false(size(f));
for h = 1:cfg.nHarm
    sig = sig | abs(f - h*f0) <= cfg.snrHalfBW;
end
sig = sig & band;
snrDb = 10 * log10(sum(P(sig)) / sum(P(band & ~sig)));

p = P(band) / sum(P(band));
p = p(p > 0);
spEn = -sum(p .* log(p)) / log(sum(band));
end


function [pkVal, T0] = acfPeak(y, fs, cfg)
y = y(:) - mean(y);
N = numel(y);
X = fft(y, 2^nextpow2(2*N));
ac = real(ifft(abs(X).^2));
ac = ac(1:N);
ac = ac ./ (N - (0:N-1)') * N;   % unbiased
ac = ac / ac(1);
lag = (0:N-1)' / fs;
rng = find(lag >= 1/cfg.hrRange(2) & lag <= 1/cfg.hrRange(1));
loc = rng(ac(rng) > ac(rng-1) & ac(rng) >= ac(rng+1));
if isempty(loc)
    pkVal = max(ac(rng));  T0 = NaN;
else
    [pkVal, j] = max(ac(loc));  T0 = lag(loc(j));
end
end


function pk = detectPeaks(y, minDist)
% Simple robust peak detection: positive local maxima -> amplitude threshold ->
% greedy selection by height to keep the minimum distance
y = y(:);
d = diff(y);
cand = find(d(1:end-1) > 0 & d(2:end) <= 0) + 1;
cand = cand(y(cand) > 0);
if isempty(cand), pk = []; return; end
cand = cand(y(cand) > 0.3 * median(y(cand)));
[~, ord] = sort(y(cand), 'descend');
cand = cand(ord);
taken = false(numel(y), 1);
pk = zeros(0, 1);
for i = 1:numel(cand)
    lo = max(1, cand(i) - minDist);  hi = min(numel(y), cand(i) + minDist);
    if ~any(taken(lo:hi))
        pk(end+1, 1) = cand(i); %#ok<AGROW>
        taken(cand(i)) = true;
    end
end
pk = sort(pk);
end


%% ======================================================================
%%                               Utilities
%% ======================================================================
function [hdr, M] = readCsv(fpath)
fid = fopen(fpath, 'r');
hdr = strtrim(strsplit(fgetl(fid), ','));
fclose(fid);
if exist('readmatrix', 'file') || exist('readmatrix', 'builtin')
    M = readmatrix(fpath, 'NumHeaderLines', 1);
else
    M = dlmread(fpath, ',', 1, 0);
end
end

function x = getCol(M, hdr, name)
j = find(strcmpi(hdr, name), 1);
if isempty(j), error('Cannot find column "%s"', name); end
x = double(M(:, j));
end

function r = pearson(a, b)
a = a - mean(a);  b = b - mean(b);
r = sum(a .* b) / sqrt(sum(a.^2) * sum(b.^2));
end

function q = prctileSimple(x, p)
x = sort(x(~isnan(x)));
n = numel(x);
if n == 0, q = NaN; return; end
pos = 1 + (n - 1) * p / 100;
lo = floor(pos);  hi = ceil(pos);
q = x(lo) + (pos - lo) * (x(hi) - x(lo));
end

function [m, a, b] = robustStats(x)
x = x(~isnan(x));
if isempty(x), m = NaN; a = NaN; b = NaN; return; end
m = prctileSimple(x, 50);  a = prctileSimple(x, 25);  b = prctileSimple(x, 75);
end

function [m, s, n] = meanStd(x)
% mean, sample SD (n-1) and number of valid windows, ignoring NaN windows
x = x(~isnan(x));
n = numel(x);
if n == 0, m = NaN; s = NaN; return; end
m = mean(x);
if n > 1, s = std(x); else, s = 0; end
end

function z = normalize01(x, direction)
lo = min(x);  hi = max(x);
if hi - lo < eps, z = 0.5 * ones(size(x)); return; end
z = (x - lo) / (hi - lo);
if direction < 0, z = 1 - z; end
end

function r = padRange(x)
span = max(x) - min(x);
if span == 0, span = 1; end
r = [min(x) - 0.05*span, max(x) + 0.05*span];
end

function saveFig(fh, fname)
set(fh, 'PaperPositionMode', 'auto');
print(fh, fname, '-dpng', '-r150');
end
