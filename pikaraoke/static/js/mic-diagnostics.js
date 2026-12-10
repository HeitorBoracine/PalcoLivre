/**
 * Phone-side microphone diagnostics for Palco Livre.
 *
 * Records a timeline (errors, socket, audio, visibility), samples the live capture every
 * second, can run active tests (HTTP and socket latency, raw microphone level per
 * configuration), and builds one text report. The server appends its own side (frames it
 * received, CPU, network, log) and saves the file, so a single report shows where the
 * signal is lost: phone, network or server.
 */
(function (global) {
  if (global.PalcoMicDiag) return;

  const MAX_EVENTS = 700;
  const MAX_SAMPLES = 300;
  const CONFIGS = [
    { name: "voz processada (eco+ruido)", ec: true, ns: true, agc: false },
    { name: "bruto", ec: false, ns: false, agc: false },
    { name: "bruto + ganho automatico", ec: false, ns: false, agc: true },
  ];

  const t0 = performance.now();
  const events = [];
  const samples = [];
  let lagMax = 0;
  let longTasks = 0;
  let longTaskMs = 0;
  let hookedTrack = null;
  let testResults = [];
  let pingResults = [];
  let httpResults = [];
  let testRunning = false;

  function stamp() {
    const s = (performance.now() - t0) / 1000;
    return s.toFixed(2).padStart(8, " ") + "s";
  }

  function safe(fn, fallback) {
    try {
      const v = fn();
      return v === undefined ? fallback : v;
    } catch (e) {
      return fallback === undefined ? "erro: " + (e && e.message ? e.message : e) : fallback;
    }
  }

  function log(tag, msg) {
    events.push(stamp() + " [" + tag + "] " + msg);
    if (events.length > MAX_EVENTS) events.shift();
  }

  function fmt(n, d) {
    return typeof n === "number" && isFinite(n) ? n.toFixed(d === undefined ? 4 : d) : String(n);
  }

  function describeError(err) {
    if (!err) return "desconhecido";
    return (err.name ? err.name + ": " : "") + (err.message || String(err));
  }

  // ---- Always-on hooks (cheap) -------------------------------------------------------

  global.addEventListener("error", (e) => log("erro-js", (e.message || "") + " @ " + (e.filename || "") + ":" + (e.lineno || "")));
  global.addEventListener("unhandledrejection", (e) => log("promessa-rejeitada", describeError(e.reason)));
  ["warn", "error"].forEach((level) => {
    const original = console[level];
    console[level] = function () {
      try {
        log("console." + level, Array.prototype.map.call(arguments, (a) => (a && a.message) || String(a)).join(" ").slice(0, 300));
      } catch (_e) {}
      return original.apply(console, arguments);
    };
  });
  document.addEventListener("visibilitychange", () => log("pagina", "visibilidade: " + document.visibilityState));
  global.addEventListener("online", () => log("rede", "online"));
  global.addEventListener("offline", () => log("rede", "OFFLINE"));
  global.addEventListener("pagehide", () => log("pagina", "pagehide"));
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", () => log("audio", "lista de dispositivos mudou"));
  }
  if (navigator.permissions && navigator.permissions.query) {
    navigator.permissions.query({ name: "microphone" }).then((p) => {
      log("permissao", "microfone: " + p.state);
      p.onchange = () => log("permissao", "microfone mudou para: " + p.state);
    }).catch(() => {});
  }
  safe(() => {
    new PerformanceObserver((list) => {
      list.getEntries().forEach((en) => {
        longTasks++;
        longTaskMs += en.duration;
        if (en.duration > 200) log("lento", "tarefa longa de " + Math.round(en.duration) + " ms");
      });
    }).observe({ entryTypes: ["longtask"] });
  });

  // Event-loop lag: a busy page (or a throttled one) shows up as timers firing late.
  let lagLast = performance.now();
  setInterval(() => {
    const now = performance.now();
    const lag = now - lagLast - 250;
    lagLast = now;
    if (lag > lagMax) lagMax = lag;
    if (lag > 500) log("lento", "loop de eventos atrasou " + Math.round(lag) + " ms");
  }, 250);

  let socketHooked = null;
  function hookSocket() {
    const s = global.socket;
    if (!s || socketHooked === s) return;
    socketHooked = s;
    log("socket", "monitorando socket (conectado=" + s.connected + ", id=" + s.id + ")");
    s.on("connect", () => log("socket", "conectou id=" + s.id + " transporte=" + safe(() => s.io.engine.transport.name)));
    s.on("disconnect", (reason) => log("socket", "DESCONECTOU: " + reason));
    s.on("connect_error", (err) => log("socket", "erro de conexao: " + describeError(err)));
    safe(() => {
      s.io.on("reconnect_attempt", (n) => log("socket", "tentativa de reconexao " + n));
      s.io.on("reconnect_error", (err) => log("socket", "erro de reconexao: " + describeError(err)));
      s.io.engine.on("upgrade", (tr) => log("socket", "transporte atualizado para " + tr.name));
      s.io.engine.on("upgradeError", (err) => log("socket", "falha ao atualizar transporte: " + describeError(err)));
    });
  }

  function hookTrack(mic) {
    const tr = safe(() => mic._stream.getAudioTracks()[0], null);
    if (!tr || tr === hookedTrack) return;
    hookedTrack = tr;
    log("audio", "trilha: " + tr.label + " estado=" + tr.readyState + " mudo=" + tr.muted);
    tr.addEventListener("mute", () => log("audio", "TRILHA FICOU MUDA (o sistema parou de entregar audio)"));
    tr.addEventListener("unmute", () => log("audio", "trilha voltou a entregar audio"));
    tr.addEventListener("ended", () => log("audio", "TRILHA ENCERRADA pelo sistema/navegador"));
  }

  // ---- 1 s sampler -------------------------------------------------------------------

  function rawLevel(mic) {
    const an = mic && mic._rawAnalyser;
    if (!an) return null;
    const buf = new Float32Array(an.fftSize);
    an.getFloatTimeDomainData(buf);
    let sum = 0;
    let peak = 0;
    for (let i = 0; i < buf.length; i++) {
      sum += buf[i] * buf[i];
      const a = Math.abs(buf[i]);
      if (a > peak) peak = a;
    }
    return { rms: Math.sqrt(sum / buf.length), peak: peak };
  }

  let prevFrames = 0;
  let prevEmitted = 0;
  let windowRawMax = 0;
  setInterval(() => {
    hookSocket();
    const mic = global.__palcoBrowserMic;
    const st = (mic && mic.stats) || {};
    const raw = mic && mic.active ? rawLevel(mic) : null;
    if (raw && raw.rms > windowRawMax) windowRawMax = raw.rms;
    samples.push({
      t: (performance.now() - t0) / 1000,
      active: !!(mic && mic.active),
      ctx: mic && mic._ctx ? mic._ctx.state : "-",
      trackMuted: safe(() => mic._stream.getAudioTracks()[0].muted, "-"),
      trackState: safe(() => mic._stream.getAudioTracks()[0].readyState, "-"),
      sock: !!(global.socket && global.socket.connected),
      framesPerSec: Math.max(0, (st.frames || 0) - prevFrames),
      emittedPerSec: Math.max(0, (st.emitted || 0) - prevEmitted),
      rawRms: raw ? raw.rms : null,
      rawPeak: raw ? raw.peak : null,
      frameRms: st.lastPayload ? st.lastPayload.rms : null,
      lag: lagMax,
      vis: document.visibilityState,
    });
    prevFrames = st.frames || 0;
    prevEmitted = st.emitted || 0;
    lagMax = 0;
    if (samples.length > MAX_SAMPLES) samples.shift();
    if (mic && mic.active) hookTrack(mic);
  }, 1000);

  // ---- Active tests ------------------------------------------------------------------

  function waitMs(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  function emitWithAck(event, payload, timeoutMs) {
    return new Promise((resolve) => {
      if (!global.socket || !global.socket.connected) return resolve({ error: "socket desconectado" });
      const timer = setTimeout(() => resolve({ error: "sem resposta em " + timeoutMs + " ms" }), timeoutMs);
      global.socket.emit(event, payload, (reply) => {
        clearTimeout(timer);
        resolve(reply || { error: "resposta vazia" });
      });
    });
  }

  async function testSocketPings(count, onProgress) {
    pingResults = [];
    for (let i = 0; i < count; i++) {
      const sent = performance.now();
      const reply = await emitWithAck("mic_diag_ping", sent, 4000);
      const rtt = performance.now() - sent;
      pingResults.push(reply.error ? { error: reply.error } : { rtt: rtt, reply: reply });
      if (onProgress) onProgress("ping " + (i + 1) + "/" + count);
      await waitMs(400);
    }
  }

  async function testHttp(count) {
    httpResults = [];
    for (let i = 0; i < count; i++) {
      const started = performance.now();
      try {
        const res = await fetch("/static/js/mic-diagnostics.js?nocache=" + Date.now(), { cache: "no-store" });
        const bytes = (await res.arrayBuffer()).byteLength;
        httpResults.push({ ms: performance.now() - started, status: res.status, bytes: bytes });
      } catch (err) {
        httpResults.push({ error: describeError(err) });
      }
    }
  }

  async function measureConfig(cfg, seconds) {
    const result = { name: cfg.name, ok: false };
    let stream = null;
    let ctx = null;
    try {
      const began = performance.now();
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: cfg.ec,
          noiseSuppression: cfg.ns,
          autoGainControl: cfg.agc,
        },
        video: false,
      });
      result.openMs = Math.round(performance.now() - began);
      const track = stream.getAudioTracks()[0];
      result.label = track.label;
      result.settings = JSON.stringify(track.getSettings ? track.getSettings() : {});
      result.muted = track.muted;
      result.readyState = track.readyState;
      const Ctx = global.AudioContext || global.webkitAudioContext;
      ctx = new Ctx();
      if (ctx.state === "suspended") await ctx.resume().catch(() => {});
      result.ctxState = ctx.state;
      result.sampleRate = ctx.sampleRate;
      const an = ctx.createAnalyser();
      an.fftSize = 2048;
      ctx.createMediaStreamSource(stream).connect(an);
      const buf = new Float32Array(an.fftSize);
      let n = 0;
      let sumSq = 0;
      let peak = 0;
      let maxRms = 0;
      let exactZero = 0;
      const until = performance.now() + seconds * 1000;
      while (performance.now() < until) {
        an.getFloatTimeDomainData(buf);
        let s = 0;
        let allZero = true;
        for (let i = 0; i < buf.length; i++) {
          const v = buf[i];
          s += v * v;
          const a = Math.abs(v);
          if (a > peak) peak = a;
          if (v !== 0) allZero = false;
        }
        const rms = Math.sqrt(s / buf.length);
        if (rms > maxRms) maxRms = rms;
        sumSq += rms * rms;
        if (allZero) exactZero++;
        n++;
        await waitMs(50);
      }
      result.reads = n;
      result.avgRms = Math.sqrt(sumSq / Math.max(n, 1));
      result.maxRms = maxRms;
      result.peak = peak;
      result.exactZeroReads = exactZero;
      result.mutedAfter = track.muted;
      result.ok = true;
    } catch (err) {
      result.error = describeError(err);
    } finally {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      if (ctx) await ctx.close().catch(() => {});
    }
    return result;
  }

  async function runFullTest(onProgress) {
    if (testRunning) return;
    testRunning = true;
    testResults = [];
    log("teste", "teste completo iniciado");
    try {
      const mic = global.__palcoBrowserMic;
      if (mic && mic.active) {
        log("teste", "microfone do app desligado durante o teste (dois acessos ao mesmo tempo atrapalham)");
        mic.stop();
        global.__palcoBrowserMic = null;
        if (typeof global.setMicActiveButton === "function") global.setMicActiveButton(false);
      }
      if (onProgress) onProgress("testando HTTP...");
      await testHttp(5);
      await testSocketPings(8, onProgress);
      for (const cfg of CONFIGS) {
        if (onProgress) onProgress("FALE/CANTE ALTO agora (3 s): " + cfg.name);
        testResults.push(await measureConfig(cfg, 3));
      }
      log("teste", "teste completo terminou");
    } finally {
      testRunning = false;
    }
  }

  // ---- Report ------------------------------------------------------------------------

  function section(title, lines) {
    return "\n===== " + title + " =====\n" + lines.join("\n") + "\n";
  }

  function staticInfo() {
    const nav = navigator;
    const conn = nav.connection || {};
    const ctxProbe = safe(() => {
      const C = global.AudioContext || global.webkitAudioContext;
      const c = new C();
      const out = { rate: c.sampleRate, base: c.baseLatency, outLat: c.outputLatency, state: c.state };
      c.close();
      return out;
    }, null);
    const lines = [
      "agora: " + new Date().toString(),
      "pagina: " + location.href,
      "contexto seguro: " + global.isSecureContext + " | protocolo: " + location.protocol,
      "navegador: " + nav.userAgent,
      "userAgentData: " + safe(() => JSON.stringify(nav.userAgentData && nav.userAgentData.brands)),
      "plataforma: " + nav.platform + " | idioma: " + nav.language + " | online: " + nav.onLine,
      "cpu (nucleos): " + nav.hardwareConcurrency + " | memoria aprox. (GB): " + nav.deviceMemory,
      "tela: " + screen.width + "x" + screen.height + " @" + global.devicePixelRatio + "x",
      "rede do celular: tipo=" + conn.effectiveType + " rtt=" + conn.rtt + "ms descida=" + conn.downlink + "Mbps economia=" + conn.saveData,
      "getUserMedia: " + !!(nav.mediaDevices && nav.mediaDevices.getUserMedia),
      "AudioContext: " + (ctxProbe ? JSON.stringify(ctxProbe) : "indisponivel"),
      "AudioWorklet: " + (typeof global.AudioWorkletNode !== "undefined"),
      "WakeLock: " + ("wakeLock" in nav) + " | MediaSession: " + ("mediaSession" in nav),
      "restricoes suportadas: " + safe(() => JSON.stringify(nav.mediaDevices.getSupportedConstraints())),
      "memoria JS (MB): " + safe(() => Math.round(performance.memory.usedJSHeapSize / 1048576) + " de " + Math.round(performance.memory.jsHeapSizeLimit / 1048576)),
      "localStorage pl_*: " + safe(() => JSON.stringify(Object.keys(localStorage).filter((k) => k.indexOf("pl_") === 0 || k.toLowerCase().indexOf("noise") >= 0 || k.toLowerCase().indexOf("palco") >= 0).reduce((o, k) => { o[k] = localStorage.getItem(k); return o; }, {}))),
      "scripts da pagina: " + Array.prototype.map.call(document.scripts, (s) => s.src).filter(Boolean).map((u) => u.replace(location.origin, "")).join(", "),
      "transporte do socket: " + safe(() => global.socket.io.engine.transport.name) + " | id: " + safe(() => global.socket.id) + " | conectado: " + safe(() => global.socket.connected),
      "tempo desde que a pagina abriu: " + Math.round((performance.now() - t0) / 1000) + " s | tarefas longas: " + longTasks + " (" + Math.round(longTaskMs) + " ms)",
    ];
    return lines;
  }

  async function asyncInfo() {
    const lines = [];
    try {
      const p = await navigator.permissions.query({ name: "microphone" });
      lines.push("permissao do microfone: " + p.state);
    } catch (err) {
      lines.push("permissao do microfone: nao foi possivel consultar (" + describeError(err) + ")");
    }
    try {
      const devs = await navigator.mediaDevices.enumerateDevices();
      const inputs = devs.filter((d) => d.kind === "audioinput");
      lines.push("entradas de audio: " + inputs.length + (inputs.length ? "" : " (NENHUMA)"));
      inputs.forEach((d) => lines.push("  - " + (d.label || "(sem nome: permissao ainda nao concedida)") + " id=" + String(d.deviceId).slice(0, 10)));
      lines.push("saidas de audio: " + devs.filter((d) => d.kind === "audiooutput").length);
    } catch (err) {
      lines.push("enumerateDevices falhou: " + describeError(err));
    }
    try {
      const b = await navigator.getBattery();
      lines.push("bateria: " + Math.round(b.level * 100) + "% carregando=" + b.charging + " (economia de energia pode silenciar o microfone em segundo plano)");
    } catch (_e) {
      lines.push("bateria: indisponivel");
    }
    return lines;
  }

  function micLines() {
    const mic = global.__palcoBrowserMic;
    if (!mic) return ["microfone do app: desligado no momento do relatorio"];
    const st = mic.stats || {};
    const tr = safe(() => mic._stream.getAudioTracks()[0], null);
    const lines = [
      "ativo: " + mic.active + " | captura: " + st.node + " | silencio absoluto detectado: " + mic.silent,
      "AudioContext: " + (mic._ctx ? mic._ctx.state + " " + mic._ctx.sampleRate + "Hz baseLatency=" + fmt(mic._ctx.baseLatency, 4) : "nenhum"),
      "quadros processados: " + st.frames + " | enviados ao servidor: " + st.emitted + " | NAO enviados (socket caido): " + st.skippedNoSocket + " | com tom detectado: " + st.pitched,
      "ultimo quadro ha: " + (st.lastFrameAt ? Math.round(performance.now() - st.lastFrameAt) + " ms" : "nunca"),
      "primeiro quadro apos: " + (st.firstFrameAt && st.startedAt ? Math.round(st.firstFrameAt - st.startedAt) + " ms" : "nunca chegou"),
      "nivel maximo (RMS) desde o inicio: " + fmt(st.maxRms || 0),
      "ultimo quadro enviado: " + JSON.stringify(st.lastPayload),
      "noise gate calibrado: " + mic.noiseGate + " (quadros abaixo disso viram silencio)",
      "erro registrado: " + (st.error || global.__palcoMicLastError || "nenhum"),
    ];
    if (tr) {
      lines.push("trilha: " + tr.label + " | estado=" + tr.readyState + " | mudo=" + tr.muted + " | habilitada=" + tr.enabled);
      lines.push("trilha settings: " + safe(() => JSON.stringify(tr.getSettings())));
      lines.push("trilha constraints: " + safe(() => JSON.stringify(tr.getConstraints())));
      lines.push("trilha capabilities: " + safe(() => JSON.stringify(tr.getCapabilities())));
    }
    return lines;
  }

  function testLines() {
    const lines = [];
    if (httpResults.length) {
      const ok = httpResults.filter((r) => !r.error);
      lines.push("HTTP (" + httpResults.length + " pedidos): " +
        (ok.length ? "ms = " + ok.map((r) => Math.round(r.ms)).join(", ") : "todos falharam") +
        httpResults.filter((r) => r.error).map((r) => " | erro: " + r.error).join(""));
    }
    if (pingResults.length) {
      const ok = pingResults.filter((r) => !r.error);
      lines.push("Socket ping (" + pingResults.length + "): " +
        (ok.length ? "ida e volta ms = " + ok.map((r) => Math.round(r.rtt)).join(", ") : "NENHUM respondeu") +
        pingResults.filter((r) => r.error).map((r) => " | erro: " + r.error).join(""));
      ok.slice(-3).forEach((r) => lines.push("  servidor respondeu: " + JSON.stringify(r.reply)));
    }
    testResults.forEach((r) => {
      if (!r.ok) {
        lines.push("CONFIG [" + r.name + "]: FALHOU -> " + r.error);
      } else {
        lines.push("CONFIG [" + r.name + "]: rms medio=" + fmt(r.avgRms) + " rms max=" + fmt(r.maxRms) + " pico=" + fmt(r.peak) +
          " leituras=" + r.reads + " leituras_zero_absoluto=" + r.exactZeroReads + " abriu em " + r.openMs + " ms");
        lines.push("   trilha: " + r.label + " | mudo=" + r.muted + "->" + r.mutedAfter + " | estado=" + r.readyState + " | ctx=" + r.ctxState + " " + r.sampleRate + "Hz");
        lines.push("   settings: " + r.settings);
      }
    });
    return lines.length ? lines : ["nenhum teste ativo executado (use 'Rodar teste completo')"];
  }

  function sampleLines() {
    const rows = samples.slice(-120).map((s) =>
      fmtNum(s.t, 1) + "s ativo=" + (s.active ? 1 : 0) + " ctx=" + s.ctx + " mudo=" + s.trackMuted + " trilha=" + s.trackState +
      " socket=" + (s.sock ? 1 : 0) + " quadros/s=" + s.framesPerSec + " enviados/s=" + s.emittedPerSec +
      " rms_cru=" + (s.rawRms === null ? "-" : fmt(s.rawRms)) + " pico_cru=" + (s.rawPeak === null ? "-" : fmt(s.rawPeak)) +
      " rms_quadro=" + (s.frameRms === null ? "-" : fmt(s.frameRms)) + " lag=" + Math.round(s.lag) + "ms vis=" + s.vis);
    return rows.length ? rows : ["sem amostras"];
  }

  function fmtNum(n, d) {
    return n.toFixed(d).padStart(7, " ");
  }

  function interpretation() {
    const out = [];
    const mic = global.__palcoBrowserMic;
    const st = (mic && mic.stats) || {};
    const recent = samples.slice(-10);
    if (!mic) out.push("- Microfone do app nao esta ativo: nada a analisar na captura ao vivo.");
    if (mic && mic.active) {
      if (!st.frames) out.push("- ATIVO MAS ZERO QUADROS: o audio nao esta chegando ao processamento (worklet/scriptprocessor travado, AudioContext suspenso ou trilha muda).");
      const rawMax = Math.max.apply(null, recent.map((s) => s.rawRms || 0).concat([0]));
      if (st.frames && rawMax < 0.0005) out.push("- O NIVEL BRUTO ESTA ZERO: o celular entrega silencio digital. A causa esta no celular/navegador (permissao do site, outro app usando o microfone, economia de energia, trilha muda), nao no servidor.");
      if (st.frames && rawMax >= 0.0005 && (st.maxRms || 0) < 0.0005) out.push("- O sinal bruto existe, mas o processamento zerou: problema nos filtros/worklet.");
      if (st.skippedNoSocket > 0) out.push("- " + st.skippedNoSocket + " quadros nao foram enviados porque o socket estava desconectado: a causa esta na conexao com o computador.");
      if (st.frames && st.emitted === 0) out.push("- Nenhum quadro foi enviado ao servidor.");
      if (recent.some((s) => s.trackMuted === true)) out.push("- A trilha de audio ficou MUDA: o sistema operacional/navegador cortou a captura.");
      if (recent.some((s) => s.ctx !== "running" && s.active)) out.push("- O AudioContext nao esta em 'running'.");
    }
    const lagPeak = Math.max.apply(null, samples.map((s) => s.lag).concat([0]));
    if (lagPeak > 400) out.push("- A pagina do celular travou/atrasou ate " + Math.round(lagPeak) + " ms: celular sobrecarregado ou aba em segundo plano.");
    const okPings = pingResults.filter((r) => !r.error);
    if (pingResults.length && !okPings.length) out.push("- Socket nao respondeu a nenhum ping: o celular nao alcanca o servidor pelo socket (firewall, certificado ou rede).");
    if (okPings.length && Math.max.apply(null, okPings.map((r) => r.rtt)) > 400) out.push("- Latencia do socket alta (>400 ms): Wi-Fi ruim ou servidor sobrecarregado.");
    const lastReply = okPings.length ? okPings[okPings.length - 1].reply : null;
    if (lastReply && lastReply.process_cpu_percent > 80) out.push("- Servidor com CPU alta (" + lastReply.process_cpu_percent + "% no processo).");
    testResults.forEach((r) => {
      if (r.ok && r.maxRms < 0.0005) out.push("- Teste [" + r.name + "]: SILENCIO TOTAL com o microfone aberto direto (sem o app): o celular nao esta entregando audio.");
      if (!r.ok) out.push("- Teste [" + r.name + "] falhou: " + r.error);
    });
    if (!out.length) out.push("- Nenhum problema evidente nos dados coletados. Se ainda falha, rode o teste completo cantando durante ele.");
    return out;
  }

  async function buildClientReport() {
    const extra = await asyncInfo();
    return (
      "RELATORIO DE DIAGNOSTICO DO MICROFONE - PALCO LIVRE (lado do celular)\n" +
      section("LEITURA AUTOMATICA (resumo das causas provaveis)", interpretation()) +
      section("DISPOSITIVO E NAVEGADOR", staticInfo().concat(extra)) +
      section("MICROFONE DO APP AGORA", micLines()) +
      section("TESTES ATIVOS", testLines()) +
      section("LINHA DO TEMPO (1 amostra por segundo, ultimas 120)", sampleLines()) +
      section("EVENTOS (erros, socket, audio, pagina)", events.slice())
    );
  }

  async function buildFullReport() {
    const clientText = await buildClientReport();
    const reply = await emitWithAck("mic_diag_report", clientText, 10000);
    if (reply.text) return { text: reply.text, path: reply.path };
    return {
      text: clientText + "\n===== SERVIDOR =====\nNAO RESPONDEU AO PEDIDO DE RELATORIO: " + reply.error + "\n",
      path: null,
    };
  }

  global.PalcoMicDiag = {
    log: log,
    buildFullReport: buildFullReport,
    runFullTest: runFullTest,
    isTesting: () => testRunning,
    reset: function () {
      events.length = 0;
      samples.length = 0;
      testResults = [];
      pingResults = [];
      httpResults = [];
      longTasks = 0;
      longTaskMs = 0;
      log("diag", "diagnostico limpo");
    },
    liveSummary: function () {
      const last = samples[samples.length - 1];
      if (!last) return "aguardando...";
      return "socket=" + (last.sock ? "ok" : "CAIDO") + " | ativo=" + last.active + " | ctx=" + last.ctx + " | quadros/s=" + last.framesPerSec +
        " | rms_cru=" + (last.rawRms === null ? "-" : fmt(last.rawRms));
    },
  };
  log("diag", "diagnostico iniciado");
})(window);
