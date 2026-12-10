/**
 * Browser / Smartphone real-time YIN pitch detector for Palco Livre scoring.
 *
 * Designed to stay accurate across tab switches and background/screen-lock:
 * 1. Captures audio on the real-time AudioWorklet thread (with ScriptProcessorNode
 *    fallback), avoiding mobile background `setInterval` throttling.
 * 2. Maintains a completely silent looping WAV + MediaSession while active so
 *    mobile browsers (especially Android Chrome) keep the audio session alive
 *    when the screen locks or loses focus.
 * 3. Automatically updates the global topbar live-mic indicator (`#topbar-live-mic-btn`).
 */
(function (global) {
  const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

  // Inline AudioWorklet processor: batches 2048-sample windows (~42ms @ 48kHz)
  // and emits every ~85ms on the real-time audio thread (never timer-throttled!)
  const PITCH_WORKLET_CODE = `
    class PalcoPitchFrameProcessor extends AudioWorkletProcessor {
      constructor() {
        super();
        this.frameSize = 2048;
        this.hopSize = Math.max(2048, Math.round(sampleRate * 0.088));
        this.ring = new Float32Array(this.frameSize);
        this.ringPos = 0;
        this.sinceEmit = 0;
      }

      process(inputs) {
        const input = inputs[0] && inputs[0][0];
        if (!input || input.length === 0) return true;
        const len = input.length;
        for (let i = 0; i < len; i++) {
          this.ring[this.ringPos] = input[i];
          this.ringPos = (this.ringPos + 1) % this.frameSize;
        }
        this.sinceEmit += len;
        if (this.sinceEmit >= this.hopSize) {
          this.sinceEmit = 0;
          const out = new Float32Array(this.frameSize);
          const firstLen = this.frameSize - this.ringPos;
          out.set(this.ring.subarray(this.ringPos), 0);
          out.set(this.ring.subarray(0, this.ringPos), firstLen);
          this.port.postMessage(out.buffer, [out.buffer]);
        }
        return true;
      }
    }
    registerProcessor("palco-pitch-frame", PalcoPitchFrameProcessor);
  `;

  function createSilentWavBlobUrl() {
    // 1 second of 8kHz mono 8-bit PCM silence (all 0x80 = zero amplitude)
    const sampleRate = 8000;
    const numSamples = sampleRate;
    const buffer = new ArrayBuffer(44 + numSamples);
    const view = new DataView(buffer);
    const writeStr = (off, str) => {
      for (let i = 0; i < str.length; i++) view.setUint8(off + i, str.charCodeAt(i));
    };
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + numSamples, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); // PCM
    view.setUint16(22, 1, true); // Mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate, true);
    view.setUint16(32, 1, true);
    view.setUint16(34, 8, true); // 8-bit
    writeStr(36, "data");
    view.setUint32(40, numSamples, true);
    new Uint8Array(buffer, 44).fill(128);
    return URL.createObjectURL(new Blob([buffer], { type: "audio/wav" }));
  }

  function hzToMidi(hz) {
    return hz > 0 ? 69 + 12 * Math.log2(hz / 440) : 0;
  }

  function midiToNote(midi) {
    if (midi <= 0) return "--";
    const nn = Math.round(midi);
    return NOTE_NAMES[((nn % 12) + 12) % 12] + (Math.floor(nn / 12) - 1);
  }

  function detectYin(buffer, sampleRate, threshold = 0.65) {
    const n = buffer.length;
    const half = Math.floor(n / 2);
    const minTau = Math.max(2, Math.floor(sampleRate / 1100));
    const maxTau = Math.min(half, Math.floor(sampleRate / 65));

    let rmsSum = 0;
    for (let i = 0; i < n; i++) rmsSum += buffer[i] * buffer[i];
    const rms = Math.sqrt(rmsSum / n);
    if (rms < 0.005) return { pitch_hz: 0, confidence: 0, rms };

    const diff = new Float32Array(maxTau);
    for (let tau = 1; tau < maxTau; tau++) {
      let sum = 0;
      for (let i = 0; i < half; i++) {
        const d = buffer[i] - buffer[i + tau];
        sum += d * d;
      }
      diff[tau] = sum;
    }

    const cmndf = new Float32Array(maxTau);
    cmndf[0] = 1;
    let runningSum = 0;
    for (let tau = 1; tau < maxTau; tau++) {
      runningSum += diff[tau];
      cmndf[tau] = runningSum > 1e-10 ? (diff[tau] * tau) / runningSum : 1;
    }

    let tauEst = -1;
    for (let tau = minTau; tau < maxTau - 1; tau++) {
      if (cmndf[tau] < threshold) {
        while (tau + 1 < maxTau && cmndf[tau + 1] < cmndf[tau]) tau++;
        tauEst = tau;
        break;
      }
    }

    if (tauEst < 0) return { pitch_hz: 0, confidence: 0, rms };

    let betterTau = tauEst;
    if (tauEst > 0 && tauEst < maxTau - 1) {
      const s0 = cmndf[tauEst - 1];
      const s1 = cmndf[tauEst];
      const s2 = cmndf[tauEst + 1];
      const denom = 2 * s1 - s2 - s0;
      if (Math.abs(denom) > 1e-10) {
        betterTau = tauEst + (s2 - s0) / (2 * denom);
      }
    }

    const pitchHz = sampleRate / betterTau;
    const confidence = Math.max(0, Math.min(1, 1 - cmndf[tauEst] / threshold));
    return { pitch_hz: pitchHz, confidence, rms };
  }

  // Who is singing: the name set in the app, and a stable id for this device so
  // the TV keeps one card per phone.
  function singerName() {
    try { return (global.Cookies && global.Cookies.get("user")) || ""; } catch (_e) { return ""; }
  }
  function singerId() {
    try {
      var id = global.localStorage.getItem("pl_singer_id");
      if (!id) {
        id = "s" + Math.random().toString(36).slice(2, 10);
        global.localStorage.setItem("pl_singer_id", id);
      }
      return id;
    } catch (_e) {
      return "";
    }
  }

  const NOISE_GATE_KEY = "palco_mic_noise_gate";

  function loadNoiseGate() {
    try {
      const value = parseFloat(localStorage.getItem(NOISE_GATE_KEY));
      return value > 0 ? value : 0;
    } catch (_e) {
      return 0;
    }
  }

  function saveNoiseGate(value) {
    try {
      localStorage.setItem(NOISE_GATE_KEY, String(value));
    } catch (_e) {}
  }

  class PalcoBrowserMic {
    constructor(socket, onFrame) {
      this.socket = socket;
      this.onFrame = onFrame;
      this.active = false;
      this._ctx = null;
      this._stream = null;
      this._captureNode = null;
      this._muteSink = null;
      this._keepAliveAudio = null;
      this._keepAliveUrl = null;
      this._wakeLock = null;
      this._boundVisibility = null;
      this._lastEmitTs = 0;
      this.stats = {
        frames: 0, lastFrameAt: 0, maxRms: 0, node: "-", error: "",
        emitted: 0, skippedNoSocket: 0, pitched: 0, startedAt: 0, firstFrameAt: 0, lastPayload: null,
      };
      this._rawAnalyser = null;
      this._silenceTimer = null;
      this._silentSeconds = 0;
      this.silent = false;
      this.onSilentChange = null;
      this._rmsSamples = null;
      this.noiseGate = loadNoiseGate();
    }

    /**
     * Measures this device's ambient noise for `durationMs` (the singer must stay quiet)
     * and keeps the result as the minimum volume that counts as singing on this device.
     * Resolves with the new gate, or null if the microphone is off.
     */
    calibrateNoise(durationMs = 2000) {
      if (!this.active) return Promise.resolve(null);
      this._rmsSamples = [];
      return new Promise((resolve) => {
        setTimeout(() => {
          const samples = this._rmsSamples || [];
          this._rmsSamples = null;
          if (samples.length < 5) return resolve(null);
          samples.sort((a, b) => a - b);
          const ambient = samples[Math.floor(samples.length * 0.75)];
          this.noiseGate = Math.max(0.005, Math.min(0.15, ambient * 1.35));
          saveNoiseGate(this.noiseGate);
          resolve(this.noiseGate);
        }, durationMs);
      });
    }

    _syncGlobalIndicator() {
      if (typeof global.syncTopbarMicIndicator === "function") {
        global.syncTopbarMicIndicator(this.active);
      }
    }

    _startBackgroundKeepAlive() {
      // 1. Silent looping audio + MediaSession keeps mobile OS audio pipeline alive on screen lock
      try {
        this._keepAliveUrl = createSilentWavBlobUrl();
        const audio = document.createElement("audio");
        audio.src = this._keepAliveUrl;
        audio.loop = true;
        audio.playsInline = true;
        audio.volume = 0.01; // Content is 100% digital silence (0x80)
        audio.play().catch(() => {});
        this._keepAliveAudio = audio;

        if ("mediaSession" in navigator) {
          try {
            navigator.mediaSession.metadata = new MediaMetadata({
              title: "Microfone Palco Livre",
              artist: "Captando sua voz para pontuação",
              album: "Palco Livre",
            });
            navigator.mediaSession.playbackState = "playing";
          } catch (_e) {}
        }
      } catch (_e) {}

      // 2. Automatically resume AudioContext if browser tries to suspend on tab switch / lock
      this._boundVisibility = () => {
        if (!this.active) return;
        if (this._ctx && this._ctx.state === "suspended") {
          this._ctx.resume().catch(() => {});
        }
        if (this._keepAliveAudio && this._keepAliveAudio.paused) {
          this._keepAliveAudio.play().catch(() => {});
        }
      };
      document.addEventListener("visibilitychange", this._boundVisibility);
    }

    _stopBackgroundKeepAlive() {
      if (this._boundVisibility) {
        document.removeEventListener("visibilitychange", this._boundVisibility);
        this._boundVisibility = null;
      }
      if (this._keepAliveAudio) {
        try {
          this._keepAliveAudio.pause();
          this._keepAliveAudio.src = "";
        } catch (_e) {}
        this._keepAliveAudio = null;
      }
      if (this._keepAliveUrl) {
        try { URL.revokeObjectURL(this._keepAliveUrl); } catch (_e) {}
        this._keepAliveUrl = null;
      }
      if ("mediaSession" in navigator) {
        try { navigator.mediaSession.playbackState = "none"; } catch (_e) {}
      }
      this.releaseWakeLock();
    }

    async requestWakeLock() {
      if (!("wakeLock" in navigator) || this._wakeLock) return false;
      try {
        this._wakeLock = await navigator.wakeLock.request("screen");
        this._wakeLock.addEventListener("release", () => {
          this._wakeLock = null;
        });
        return true;
      } catch (_e) {
        return false;
      }
    }

    releaseWakeLock() {
      if (this._wakeLock) {
        try { this._wakeLock.release(); } catch (_e) {}
        this._wakeLock = null;
      }
    }

    _processSamples(float32Samples) {
      if (!this.active || !this._ctx) return;
      this.stats.frames++;
      this.stats.lastFrameAt = performance.now();
      if (!this.stats.firstFrameAt) this.stats.firstFrameAt = this.stats.lastFrameAt;
      const res = detectYin(float32Samples, this._ctx.sampleRate, 0.65);
      if (res.rms > this.stats.maxRms) this.stats.maxRms = res.rms;
      if (this._rmsSamples) this._rmsSamples.push(res.rms);
      // Below this device's calibrated noise level: report silence instead of a pitch.
      if (this.noiseGate && res.rms < this.noiseGate) {
        res.pitch_hz = 0;
        res.confidence = 0;
      }
      const midi = hzToMidi(res.pitch_hz);
      const payload = {
        pitch_hz: Number(res.pitch_hz.toFixed(1)),
        confidence: Number(res.confidence.toFixed(2)),
        rms: Number(res.rms.toFixed(4)),
        note_name: res.pitch_hz > 65 && res.confidence >= 0.3 ? midiToNote(midi) : "--",
        singer_name: singerName(),
        singer_id: singerId(),
      };
      this.stats.lastPayload = payload;
      if (payload.pitch_hz > 0) this.stats.pitched++;
      if (this.socket && this.socket.connected) {
        this.socket.emit("mic_pitch_frame", payload);
        this.stats.emitted++;
      } else {
        this.stats.skippedNoSocket++;
      }
      if (typeof this.onFrame === "function") {
        this.onFrame(payload);
      }
    }

    async start() {
      if (this.active) return true;
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error(
          "O navegador bloqueou o microfone. No celular via Wi-Fi, acesse por HTTPS ou use o microfone conectado no notebook."
        );
      }

      this._stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: false,
        },
        video: false,
      });

      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      this._ctx = new AudioCtx({ latencyHint: "interactive" });
      if (this._ctx.state === "suspended") {
        await this._ctx.resume().catch(() => {});
      }
      this._ctx.onstatechange = () => {
        if (window.PalcoMicDiag) window.PalcoMicDiag.log("audio", "AudioContext -> " + (this._ctx && this._ctx.state));
        if (this.active && this._ctx && this._ctx.state === "suspended") {
          this._ctx.resume().catch(() => {});
        }
      };

      const source = this._ctx.createMediaStreamSource(this._stream);

      // Tap straight off the stream (before filters and worklet) to tell "the phone delivers
      // digital silence" apart from "our processing lost the signal".
      this._rawAnalyser = this._ctx.createAnalyser();
      this._rawAnalyser.fftSize = 2048;
      source.connect(this._rawAnalyser);

      // 200-3500 Hz bandpass filter for vocal pitch analysis
      const hp = this._ctx.createBiquadFilter();
      hp.type = "highpass";
      hp.frequency.value = 200;

      const lp = this._ctx.createBiquadFilter();
      lp.type = "lowpass";
      lp.frequency.value = 3500;

      // Silent sink so Web Audio pulls the audio thread without outputting any sound
      this._muteSink = this._ctx.createGain();
      this._muteSink.gain.value = 0;
      this._muteSink.connect(this._ctx.destination);

      source.connect(hp);
      hp.connect(lp);

      this.active = true;
      this.stats.startedAt = performance.now();
      this._startBackgroundKeepAlive();
      this._watchForDigitalSilence();
      this._syncGlobalIndicator();

      if (this._ctx.audioWorklet && typeof AudioWorkletNode === "function") {
        try {
          const blob = new Blob([PITCH_WORKLET_CODE], { type: "application/javascript" });
          const url = URL.createObjectURL(blob);
          try {
            await this._ctx.audioWorklet.addModule(url);
          } finally {
            URL.revokeObjectURL(url);
          }
          const node = new AudioWorkletNode(this._ctx, "palco-pitch-frame", {
            numberOfInputs: 1,
            numberOfOutputs: 1,
            channelCount: 1,
          });
          node.port.onmessage = (ev) => {
            if (ev.data) this._processSamples(new Float32Array(ev.data));
          };
          lp.connect(node);
          node.connect(this._muteSink);
          this._captureNode = node;
          return true;
        } catch (err) {
          console.warn("AudioWorklet pitch fallback to ScriptProcessor:", err);
        }
      }

      // Universal fallback (ScriptProcessorNode on audio thread)
      const sp = this._ctx.createScriptProcessor(2048, 1, 1);
      sp.onaudioprocess = (ev) => {
        if (!this.active) return;
        const now = performance.now();
        if (now - this._lastEmitTs < 80) return;
        this._lastEmitTs = now;
        this._processSamples(ev.inputBuffer.getChannelData(0));
      };
      lp.connect(sp);
      sp.connect(this._muteSink);
      this._captureNode = sp;
      return true;
    }

    /**
     * Flags a phone that delivers exact zeros (typically audio routed to a paired Bluetooth
     * device, e.g. Windows "Link to phone"), so the singer is told instead of left guessing.
     */
    _watchForDigitalSilence() {
      this._silentSeconds = 0;
      this._silenceTimer = setInterval(() => {
        const an = this._rawAnalyser;
        if (!this.active || !an) return;
        const buf = new Float32Array(an.fftSize);
        an.getFloatTimeDomainData(buf);
        const exactZero = buf.every((v) => v === 0);
        this._silentSeconds = exactZero ? this._silentSeconds + 1 : 0;
        const silent = this._silentSeconds >= 5;
        if (silent !== this.silent) {
          this.silent = silent;
          if (typeof this.onSilentChange === "function") this.onSilentChange(silent);
        }
      }, 1000);
    }

    stop() {
      this.active = false;
      if (this._silenceTimer) {
        clearInterval(this._silenceTimer);
        this._silenceTimer = null;
      }
      this._rawAnalyser = null;
      this.silent = false;
      this._stopBackgroundKeepAlive();
      if (this._captureNode) {
        try {
          if (this._captureNode.port) this._captureNode.port.onmessage = null;
          if (this._captureNode.onaudioprocess) this._captureNode.onaudioprocess = null;
          this._captureNode.disconnect();
        } catch (_e) {}
        this._captureNode = null;
      }
      if (this._muteSink) {
        try { this._muteSink.disconnect(); } catch (_e) {}
        this._muteSink = null;
      }
      if (this._stream) {
        this._stream.getTracks().forEach((t) => t.stop());
        this._stream = null;
      }
      if (this._ctx) {
        this._ctx.onstatechange = null;
        this._ctx.close().catch(() => {});
        this._ctx = null;
      }
      this._syncGlobalIndicator();
    }
  }

  global.PalcoBrowserMic = PalcoBrowserMic;
})(window);
