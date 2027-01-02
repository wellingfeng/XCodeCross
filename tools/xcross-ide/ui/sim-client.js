/* XCodeCross IDE — iOS Simulator data-plane client, AVCC demuxer, WebCodecs player, input encoders */
(function () {
  'use strict';

  const TAG_DESCRIPTION = 0x01;
  const TAG_KEYFRAME = 0x02;
  const TAG_DELTA = 0x03;
  const TAG_SEED = 0x04;
  const MAX_FRAME_BYTES = 64 * 1024 * 1024;
  const DEFAULT_CODEC = 'avc1.640028';
  const PROTECTED_UDID = '9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB';
  const EMPTY_BYTES = new Uint8Array(0);

  function clamp01(v) {
    const n = Number(v);
    if (!Number.isFinite(n)) return 0;
    return n < 0 ? 0 : n > 1 ? 1 : n;
  }

  function toHex(n) {
    return (Number(n) & 0xff).toString(16).toUpperCase().padStart(2, '0');
  }

  function codecFromDescription(desc) {
    if (desc && desc.length >= 4) {
      return 'avc1.' + toHex(desc[1]) + toHex(desc[2]) + toHex(desc[3]);
    }
    return DEFAULT_CODEC;
  }

  function isProtectedDevice(d) {
    if (!d || typeof d !== 'object') return false;
    if (d.protected || d.protectedDevice || d.isProtected) return true;
    const u = d.udid || d.UDID || '';
    return typeof u === 'string' && u.toUpperCase() === PROTECTED_UDID;
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function safeCall(fn, ...args) {
    if (typeof fn !== 'function') return;
    try {
      fn(...args);
    } catch (e) {
      console.warn('[XCSim] callback error:', e);
    }
  }

  async function httpJson(url, options) {
    const opts = Object.assign({ method: 'GET' }, options || {});
    const headers = Object.assign({}, opts.headers || {});
    let body = opts.body;
    if (body !== undefined && body !== null && typeof body !== 'string') {
      body = JSON.stringify(body);
      if (!headers['Content-Type'] && !headers['content-type']) {
        headers['Content-Type'] = 'application/json';
      }
    }
    const hasBody = body !== undefined && body !== null;
    let timeoutTimer = null;
    let controller = null;
    let callerSignal = opts.signal || null;
    if (opts.timeoutMs && opts.timeoutMs > 0 && typeof AbortController !== 'undefined') {
      controller = new AbortController();
      if (callerSignal) {
        if (callerSignal.aborted) controller.abort();
        else callerSignal.addEventListener('abort', () => controller.abort(), { once: true });
      }
      timeoutTimer = setTimeout(() => {
        try { controller.abort(); } catch (_) {}
      }, opts.timeoutMs);
    }
    try {
      const fetchOpts = { method: opts.method || 'GET', headers, cache: opts.cache || 'no-store' };
      if (hasBody && (opts.method || 'GET').toUpperCase() !== 'GET' && (opts.method || 'GET').toUpperCase() !== 'HEAD') {
        fetchOpts.body = body;
      } else if (hasBody) {
        fetchOpts.body = body;
      }
      fetchOpts.signal = controller ? controller.signal : (callerSignal || undefined);
      const res = await fetch(url, fetchOpts);
      const text = await res.text();
      let data = null;
      let parsed = false;
      if (text && text.length) {
        try {
          data = JSON.parse(text);
          parsed = true;
        } catch (_) {
          data = text;
        }
      }
      const dataOk = data && typeof data === 'object' && !Array.isArray(data) && data.ok !== undefined ? !!data.ok : true;
      const ok = res.ok && dataOk;
      const error = ok
        ? null
        : (data && typeof data === 'object' && data.error ? String(data.error) : 'HTTP ' + res.status);
      return { ok, status: res.status, data: parsed || text ? data : null, rawText: text, error };
    } catch (err) {
      const msg = err && err.name === 'AbortError' ? '请求超时或被取消' : String((err && err.message) || err);
      return { ok: false, status: 0, data: null, error: msg };
    } finally {
      if (timeoutTimer) clearTimeout(timeoutTimer);
    }
  }

  function ensureApi(path) {
    if (path.startsWith('/api/')) return path;
    return path.startsWith('/') ? '/api' + path : '/api/' + path;
  }

  async function apiRpc(method, path, body) {
    const m = String(method || 'GET').toUpperCase();
    const payload = { method: m, path };
    if (body !== undefined) payload.body = body;
    const res = await httpJson(ensureApi('/api/sim/rpc'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: payload,
      timeoutMs: 45000,
    });
    if (res.data && typeof res.data === 'object') {
      try {
        Object.defineProperty(res.data, '__httpStatus', { value: res.status, enumerable: false, configurable: true });
      } catch (_) {}
      return res.data;
    }
    return { ok: false, error: res.error || ('HTTP ' + res.status), __httpStatus: res.status };
  }

  function isRpcSuccess(j) {
    if (j === null || j === undefined) return false;
    if (typeof j !== 'object') return true;
    if (typeof j.__httpStatus === 'number' && (j.__httpStatus < 200 || j.__httpStatus >= 300)) return false;
    if (j.ok !== undefined) return !!j.ok;
    if (j.error) return false;
    return true;
  }

  function unwrapPayload(j) {
    if (!j || typeof j !== 'object' || !isRpcSuccess(j)) return j;
    const keys = Object.keys(j);
    if ('data' in j && keys.every((k) => ['ok', 'data', 'status', 'statusCode', 'message'].includes(k))) {
      if (j.data !== null && typeof j.data === 'object') return j.data;
    }
    if ('result' in j && keys.every((k) => ['ok', 'result', 'status', 'statusCode', 'message'].includes(k))) {
      if (j.result !== null && typeof j.result === 'object') return j.result;
    }
    return j;
  }

  function looksLikeMissingRoute(j) {
    if (isRpcSuccess(j)) return false;
    const status = j && typeof j.__httpStatus === 'number' ? j.__httpStatus : 0;
    if (status === 404 || status === 405 || status === 501) return true;
    const msg = String((j && (j.error || j.message || j.detail)) || '').toLowerCase();
    return /not found|no route|unknown (tool|route|path|command)|unrecognized|unsupported (tool|route|path|command)|cannot (get|post)|not implemented/.test(msg);
  }

  class AVCCDemuxer {
    constructor(handlers) {
      this.handlers = typeof handlers === 'function' ? { onMessage: handlers } : (handlers || {});
      this.buf = EMPTY_BYTES;
      this.offset = 0;
      this.messagesSeen = 0;
    }

    get bufferedBytes() {
      return Math.max(0, this.buf.length - this.offset);
    }

    reset() {
      this.buf = EMPTY_BYTES;
      this.offset = 0;
    }

    clear() {
      this.reset();
    }

    _emit(msg, out) {
      this.messagesSeen += 1;
      const h = this.handlers;
      safeCall(h.onMessage, msg);
      if (msg.tag === TAG_DESCRIPTION) {
        safeCall(h.onDescription, msg.payload, msg);
        safeCall(h.onConfig, msg.payload, msg);
      } else if (msg.tag === TAG_KEYFRAME) {
        safeCall(h.onKeyframe, msg.payload, msg);
        safeCall(h.onChunk, msg);
      } else if (msg.tag === TAG_DELTA) {
        safeCall(h.onDelta, msg.payload, msg);
        safeCall(h.onChunk, msg);
      } else if (msg.tag === TAG_SEED) {
        safeCall(h.onSeed, msg.payload, msg);
        safeCall(h.onJPEGSeed, msg.payload, msg);
      }
      out.push(msg);
    }

    push(chunk) {
      const out = [];
      if (!chunk) return out;
      let u8 = null;
      if (chunk instanceof Uint8Array) u8 = chunk;
      else if (chunk instanceof ArrayBuffer) u8 = new Uint8Array(chunk);
      else if (ArrayBuffer.isView(chunk)) u8 = new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength);
      if (!u8 || u8.byteLength === 0) return out;

      const leftover = this.offset < this.buf.length ? this.buf.subarray(this.offset) : EMPTY_BYTES;
      if (leftover.length === 0) {
        this.buf = u8;
        this.offset = 0;
      } else {
        const merged = new Uint8Array(leftover.length + u8.byteLength);
        merged.set(leftover, 0);
        merged.set(u8, leftover.length);
        this.buf = merged;
        this.offset = 0;
      }

      const b = this.buf;
      const dv = new DataView(b.buffer, b.byteOffset, b.byteLength);
      while (b.length - this.offset >= 4) {
        const o = this.offset;
        const len = dv.getUint32(o, false);
        if (len < 1 || len > MAX_FRAME_BYTES) {
          safeCallError(this.handlers.onError, new Error('Invalid AVCC frame length: ' + len));
          this.reset();
          return out;
        }
        const total = 4 + len;
        if (b.length - o < total) break;
        const tag = b[o + 4];
        const payload = b.subarray(o + 5, o + total);
        let type = 'unknown';
        if (tag === TAG_DESCRIPTION) type = 'description';
        else if (tag === TAG_KEYFRAME) type = 'key';
        else if (tag === TAG_DELTA) type = 'delta';
        else if (tag === TAG_SEED) type = 'seed';
        this.offset += total;
        this._emit({ tag, type, payload, data: payload, length: len - 1 }, out);
      }

      if (this.offset >= b.length) {
        this.reset();
      } else if (this.offset > 262144 || (this.offset > 0 && this.offset >= b.length >> 1 && this.offset > 65536)) {
        const rem = b.subarray(this.offset).slice();
        this.buf = rem;
        this.offset = 0;
      }
      return out;
    }

    feed(chunk) {
      return this.push(chunk);
    }

    write(chunk) {
      return this.push(chunk);
    }
  }

  function safeCallError(fn, err) {
    if (typeof fn === 'function') {
      try { fn(err); } catch (_) {}
    } else {
      console.warn('[XCSim]', err && err.message ? err.message : err);
    }
  }

  class SimPlayer {
    constructor(options) {
      const opts = options || {};
      this.opts = opts;
      this.container = opts.container || null;
      this.canvas = opts.canvas || document.createElement('canvas');
      this.img = opts.img || document.createElement('img');
      this.box = null;
      this.padding = typeof opts.padding === 'number' ? opts.padding : 12;
      this.firstFrameTimeoutMs = opts.firstFrameTimeoutMs || 12000;
      this.avccUpgradeIntervalMs = opts.avccUpgradeIntervalMs || 12000;
      this._avccUpgradeTimer = null;
      this._avccUpgradeAttempts = 0;
      this.mjpegFramesRendered = 0;
      this.videoW = 0;
      this.videoH = 0;
      this.mode = 'none';
      this.reason = '';
      this.running = false;
      this.connected = false;
      this.firstFrameRendered = false;
      this.avccLive = false;
      this._mjpegCovering = false;
      this._waitingKey = false;
      this._ctx = null;
      this._lastDataAt = Date.now();
      this._lastStallHandledAt = 0;
      this.framesDecoded = 0;
      this.framesRendered = 0;
      this.droppedFrames = 0;
      this.bitrateKbps = 0;
      this.fps = 0;
      this.rttMs = 0;
      this.codec = '';
      this.description = null;
      this.decoder = null;
      this.decoderConfigured = false;
      this.sawKeyframe = false;

      this._t0Perf = 0;
      this._lastTsUs = -1;
      this._bytesTotal = 0;
      this._bytesLastTick = 0;
      this._framesLastTick = 0;
      this._lastTickPerf = 0;
      this._consecutiveDrops = 0;
      this._cfgGen = 0;
      this._sessionGen = 0;
      this._triedSoftwareFallback = false;
      this._pendingChunks = [];
      this._streamAbort = null;
      this._reader = null;
      this._firstFrameTimer = null;
      this._metricsTimer = null;
      this._mjpegRetryTimer = null;
      this._seedBlobUrl = null;
      this._demuxer = null;

      this._setupDom(opts);
    }

    _setupDom(opts) {
      if (this.container) {
        if (getComputedStyle(this.container).position === 'static') {
          this.container.style.position = 'relative';
        }
      }
      this.box = opts.box || document.createElement('div');
      this.box.className = this.box.className || 'xcs-player-box';
      this.box.style.position = 'relative';
      this.box.style.overflow = 'hidden';
      this.box.style.background = '#000';
      this.box.style.flexShrink = '0';

      for (const el of [this.canvas, this.img]) {
        el.style.position = 'absolute';
        el.style.left = '0';
        el.style.top = '0';
        el.style.width = '100%';
        el.style.height = '100%';
        el.style.display = 'block';
      }
      this.canvas.style.zIndex = '1';
      this.img.style.zIndex = '2';
      this.img.style.display = 'none';
      this.img.style.objectFit = 'fill';
      this.img.draggable = false;
      if (!this.img.alt) this.img.alt = '';
      this.img.addEventListener('load', () => {
        this._lastDataAt = Date.now();
        if (this.mode === 'mjpeg') this.mjpegFramesRendered += 1;
        if (this.img.naturalWidth > 0 && this.img.naturalHeight > 0) {
          if (this.mode === 'mjpeg' || !this.avccLive) {
            this.videoW = this.img.naturalWidth;
            this.videoH = this.img.naturalHeight;
            if (this.canvas.width !== this.videoW || this.canvas.height !== this.videoH) {
              this.canvas.width = this.videoW;
              this.canvas.height = this.videoH;
            }
          }
          this.fit();
          safeCall(this.opts.onResize, this.videoW, this.videoH, this);
        }
      });

      if (this.container) {
        if (this.box.parentNode !== this.container) {
          this.container.appendChild(this.box);
        }
        if (this.canvas.parentNode !== this.box) this.box.appendChild(this.canvas);
        if (this.img.parentNode !== this.box) this.box.appendChild(this.img);
      }
    }

    get useMJPEG() {
      return this.mode === 'mjpeg';
    }

    get isMJPEG() {
      return this.mode === 'mjpeg';
    }

    _emitMode(reason) {
      this.reason = reason || this.reason || '';
      safeCall(this.opts.onModeChange, this.mode, this.reason, this);
    }

    _reportError(err, fatal) {
      const msg = err && err.message ? err.message : String(err || 'unknown error');
      safeCall(this.opts.onError, msg, !!fatal, this);
    }

    fit() {
      if (!this.container || !this.box) return;
      const parent = this.container;
      const availW = Math.max(1, parent.clientWidth || 640) - this.padding * 2;
      const availH = Math.max(1, parent.clientHeight || 480) - this.padding * 2;
      const w = this.videoW || this.canvas.width || (this.mode === 'mjpeg' ? 390 : 390);
      const h = this.videoH || this.canvas.height || 844;
      const scale = Math.min(availW / Math.max(1, w), availH / Math.max(1, h));
      const cw = Math.max(1, Math.floor(w * scale));
      const ch = Math.max(1, Math.floor(h * scale));
      const wpx = cw + 'px';
      const hpx = ch + 'px';
      if (this.box.style.width !== wpx) this.box.style.width = wpx;
      if (this.box.style.height !== hpx) this.box.style.height = hpx;
    }

    _closeDecoder() {
      const d = this.decoder;
      this.decoder = null;
      this.decoderConfigured = false;
      if (d) {
        try {
          if (d.state !== 'closed') d.close();
        } catch (_) {}
      }
    }

    _abortStream() {
      if (this._streamAbort) {
        try { this._streamAbort.abort(); } catch (_) {}
        this._streamAbort = null;
      }
      if (this._reader) {
        try {
          const p = this._reader.cancel();
          if (p && typeof p.catch === 'function') p.catch(() => {});
        } catch (_) {}
        this._reader = null;
      }
    }

    _clearTimers() {
      if (this._firstFrameTimer) { clearTimeout(this._firstFrameTimer); this._firstFrameTimer = null; }
      if (this._metricsTimer) { clearInterval(this._metricsTimer); this._metricsTimer = null; }
      if (this._mjpegRetryTimer) { clearTimeout(this._mjpegRetryTimer); this._mjpegRetryTimer = null; }
      if (this._avccUpgradeTimer) { clearTimeout(this._avccUpgradeTimer); this._avccUpgradeTimer = null; }
    }

    _revokeSeedUrl() {
      if (this._seedBlobUrl) {
        try { URL.revokeObjectURL(this._seedBlobUrl); } catch (_) {}
        this._seedBlobUrl = null;
      }
    }

    stop() {
      this.running = false;
      this.connected = false;
      this.avccLive = false;
      this._mjpegCovering = false;
      this._waitingKey = false;
      this._sessionGen += 1;
      this._cfgGen += 1;
      this._clearTimers();
      this._abortStream();
      this._closeDecoder();
      this._pendingChunks.length = 0;
      this._revokeSeedUrl();
      try { this.img.removeAttribute('src'); } catch (_) {}
      this.img.style.display = 'none';
      this.canvas.style.visibility = 'visible';
      this.mode = 'none';
      this.fps = 0;
      this.bitrateKbps = 0;
      this._emitMode('stopped');
    }

    close() {
      this.stop();
    }

    destroy() {
      this.stop();
      try { this.box.remove(); } catch (_) {}
    }

    setRtt(ms) {
      if (Number.isFinite(ms) && ms >= 0) this.rttMs = ms;
    }

    getMetrics() {
      return {
        mode: this.mode,
        avccLive: !!this.avccLive,
        width: this.canvas.width || 0,
        height: this.canvas.height || 0,
        fps: Math.round((this.fps || 0) * 10) / 10,
        rttMs: Math.round(this.rttMs || 0),
        bitrateKbps: Math.round(this.bitrateKbps || 0),
        framesDecoded: this.framesDecoded || 0,
      };
    }

    async start(target, udidArg) {
      let url, token, udid;
      if (typeof target === 'object' && target !== null) {
        url = target.url;
        token = target.token;
        udid = target.udid || udidArg;
      } else {
        url = arguments[0];
        token = arguments[1];
        udid = arguments[2] || udidArg;
      }
      this.stop();
      if (!url || !udid) {
        this._reportError('缺少模拟器隧道地址或设备 UDID', true);
        throw new Error('SimPlayer.start requires url and udid');
      }
      const baseUrl = String(url).replace(/\/+$/, '');
      const tok = token || '';
      this._baseUrl = baseUrl;
      this._token = tok;
      this._udid = udid;
      const streamBase = baseUrl + '/devices/' + encodeURIComponent(udid);
      const tokenQs = '?token=' + encodeURIComponent(tok);

      this._sessionGen += 1;
      const gen = this._sessionGen;
      this.running = true;
      this.connected = false;
      this.firstFrameRendered = false;
      this.avccLive = false;
      this._mjpegCovering = false;
      this._waitingKey = false;
      this._lastDataAt = Date.now();
      this._lastStallHandledAt = 0;
      this.framesDecoded = 0;
      this.framesRendered = 0;
      this.mjpegFramesRendered = 0;
      this._avccUpgradeAttempts = 0;
      this.droppedFrames = 0;
      this.bitrateKbps = 0;
      this.fps = 0;
      this.sawKeyframe = false;
      this.decoderConfigured = false;
      this._triedSoftwareFallback = false;
      this._pendingChunks.length = 0;
      this._lastTsUs = -1;
      this._bytesTotal = 0;
      this._bytesLastTick = 0;
      this._framesLastTick = 0;
      this._lastTickPerf = performance.now();
      this._t0Perf = performance.now();
      this.canvas.style.visibility = 'visible';
      this.img.style.display = 'none';
      this.mode = 'none';
      this._emitMode('starting');

      this._metricsTimer = setInterval(() => {
        if (!this.running || gen !== this._sessionGen) return;
        const now = performance.now();
        const dt = Math.max(0.05, (now - this._lastTickPerf) / 1000);
        const bDelta = this._bytesTotal - this._bytesLastTick;
        const fDelta = (this.framesRendered + this.mjpegFramesRendered) - this._framesLastTick;
        this.bitrateKbps = Math.max(0, (bDelta * 8) / 1000 / dt);
        this.fps = Math.max(0, fDelta / dt);
        this._bytesLastTick = this._bytesTotal;
        this._framesLastTick = this.framesRendered + this.mjpegFramesRendered;
        this._lastTickPerf = now;
        if (Date.now() - this._lastDataAt > 6000) {
          this._handleStreamStall('no-data-6s');
          return;
        }
        safeCall(this.opts.onMetrics, this.getMetrics(), this);
      }, 500);

      const canWebCodecs = typeof window.VideoDecoder === 'function' && typeof window.EncodedVideoChunk === 'function';
      if (canWebCodecs) {
        this._firstFrameTimer = setTimeout(() => {
          if (!this.running || gen !== this._sessionGen || this.avccLive) return;
          this.fallbackToMJPEG('first-frame-timeout');
        }, this.firstFrameTimeoutMs);
      }

      this._demuxer = new AVCCDemuxer({
        onDescription: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') {
            this._handleDescription(payload).catch((e) => this._onDecoderError(e));
          }
        },
        onKeyframe: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleChunk('key', payload);
        },
        onDelta: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleChunk('delta', payload);
        },
        onSeed: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleSeed(payload);
        },
        onError: (err) => {
          this._reportError('AVCC 流解析错误: ' + (err && err.message ? err.message : err), false);
        },
      });

      if (!canWebCodecs) {
        this.fallbackToMJPEG('no-webcodecs');
      } else {
        this._openAvccStream(this._avccStreamUrl(), gen).catch((err) => {
          if (!this.running || gen !== this._sessionGen) return;
          if (err && err.name === 'AbortError') return;
          if (this.mode === 'mjpeg' && !this._mjpegCovering) return;
          if (!this.avccLive) this.fallbackToMJPEG('avcc-stream-error: ' + ((err && err.message) || err));
          else this._handleStreamStall('avcc-stream-error');
        });
      }
      return this;
    }

    connect(info, udid) {
      return this.start(Object.assign({}, info || {}, { udid: udid || (info && info.udid) }));
    }

    _targetStreamWidth() {
      const cw = (this.box && this.box.clientWidth) || (this.container && this.container.clientWidth) || 0;
      const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
      let w = cw > 120 ? Math.round((cw * dpr * 1.2) / 2) * 2 : 960;
      if (w < 640) w = 640;
      if (w > 1280) w = 1280;
      return w;
    }

    _avccStreamUrl() {
      const w = this._targetStreamWidth();
      const fps = this.opts.targetFps || 60;
      return this._baseUrl + '/devices/' + encodeURIComponent(this._udid) + '/stream.avcc?token=' +
        encodeURIComponent(this._token || '') + '&w=' + w + '&fps=' + fps;
    }

    _handleStreamStall(reason) {
      if (!this.running) return;
      const now = Date.now();
      if (now - (this._lastStallHandledAt || 0) < 3000) return;
      this._lastStallHandledAt = now;
      this.connected = false;
      if (typeof this.opts.onStreamStall === 'function') {
        safeCall(this.opts.onStreamStall, reason || 'stall', this);
        return;
      }
      this._lastDataAt = now;
      if (!this._baseUrl || !this._udid) return;
      try {
        Promise.resolve(this.start({ url: this._baseUrl, token: this._token, udid: this._udid })).catch(() => {});
      } catch (_) {}
    }

    async _openAvccStream(streamUrl, gen) {
      const ac = new AbortController();
      this._streamAbort = ac;
      let headerTimedOut = false;
      const hdrTimer = setTimeout(() => {
        headerTimedOut = true;
        try { ac.abort(); } catch (_) {}
      }, 9000);
      let res;
      try {
        res = await fetch(streamUrl, { method: 'GET', signal: ac.signal, cache: 'no-store' });
      } catch (e) {
        clearTimeout(hdrTimer);
        if (headerTimedOut) {
          if (this.running && gen === this._sessionGen) this._handleStreamStall('avcc-header-timeout');
          return;
        }
        throw e;
      }
      clearTimeout(hdrTimer);
      if (!this.running || gen !== this._sessionGen) return;
      if (!res.ok) throw new Error('stream.avcc HTTP ' + res.status);
      if (!res.body || typeof res.body.getReader !== 'function') throw new Error('ReadableStream unsupported');
      const reader = res.body.getReader();
      this._reader = reader;
      while (this.running && gen === this._sessionGen) {
        if (this.mode === 'mjpeg' && !this._mjpegCovering) {
          try { reader.cancel().catch(() => {}); } catch (_) {}
          break;
        }
        const r = await reader.read();
        if (!this.running || gen !== this._sessionGen) {
          try { reader.cancel().catch(() => {}); } catch (_) {}
          break;
        }
        if (this.mode === 'mjpeg' && !this._mjpegCovering) {
          try { reader.cancel().catch(() => {}); } catch (_) {}
          break;
        }
        if (r.done) {
          if (!this.avccLive) {
            if (this.mode !== 'mjpeg') this.fallbackToMJPEG('stream-ended-before-frame');
          } else {
            this._handleStreamStall('avcc-eof');
          }
          break;
        }
        const chunk = r.value;
        if (chunk && chunk.byteLength > 0) {
          this._lastDataAt = Date.now();
          this._bytesTotal += chunk.byteLength;
          if (!this.connected) {
            this.connected = true;
            if (this.mode === 'none' || this.mode === 'avcc') {
              this.mode = 'avcc';
              this._emitMode('streaming');
            }
          }
          try {
            this._demuxer.push(chunk);
          } catch (e) {
            this._reportError('AVCC demux exception: ' + (e.message || e), false);
          }
        }
      }
    }

    fallbackToMJPEGIfIdle(msg) {
      if (this.running && !this.avccLive) this.fallbackToMJPEG(msg || 'idle-fallback');
    }

    fallbackToMJPEG(reason) {
      if (!this.running) return;
      if (this.mode === 'mjpeg' && !this._mjpegCovering) return;
      this.mode = 'mjpeg';
      this.avccLive = false;
      this._mjpegCovering = true;
      this.connected = false;
      this._cfgGen += 1;
      if (this._firstFrameTimer) { clearTimeout(this._firstFrameTimer); this._firstFrameTimer = null; }
      this._abortStream();
      this._closeDecoder();
      this._revokeSeedUrl();
      this._pendingChunks.length = 0;
      this.decoderConfigured = false;
      this.sawKeyframe = false;
      this._waitingKey = false;
      this._bytesLastTick = this._bytesTotal;
      this._framesLastTick = this.framesRendered + this.mjpegFramesRendered;
      this._lastTickPerf = performance.now();
      this._lastDataAt = Date.now();

      this.canvas.style.visibility = 'hidden';
      this.img.style.display = 'block';
      this._mjpegWatchdogStart();
      this._setMjpegSrc();
      this._emitMode(reason || 'mjpeg');
      if (reason !== 'no-webcodecs') this._scheduleAvccUpgrade();
    }

    _scheduleAvccUpgrade() {
      if (!this.running || this._avccUpgradeTimer) return;
      const delay = this._avccUpgradeAttempts === 0 ? 1500 : Math.min(12000, 1500 + this._avccUpgradeAttempts * 2000);
      this._avccUpgradeTimer = setTimeout(() => {
        this._avccUpgradeTimer = null;
        this._attemptAvccUpgrade();
      }, delay);
    }

    _attemptAvccUpgrade() {
      if (this._avccUpgradeTimer) { clearTimeout(this._avccUpgradeTimer); this._avccUpgradeTimer = null; }
      if (!this.running || this.mode !== 'mjpeg' || this.avccLive) return;
      if (typeof window.VideoDecoder !== 'function' || typeof window.EncodedVideoChunk !== 'function') return;
      if (!this._baseUrl || !this._udid) return;
      this._avccUpgradeAttempts += 1;
      const gen = this._sessionGen;
      // Keep the live MJPEG <img> covering the canvas until an AVCC frame is drawn.
      this.mode = 'avcc';
      this._mjpegCovering = true;
      this.connected = true;
      this.decoderConfigured = false;
      this.sawKeyframe = false;
      this._waitingKey = false;
      this._triedSoftwareFallback = false;
      this._pendingChunks.length = 0;
      this._bytesLastTick = this._bytesTotal;
      this._framesLastTick = this.framesRendered + this.mjpegFramesRendered;
      this._lastTickPerf = performance.now();
      this.canvas.style.visibility = 'hidden';
      this._firstFrameTimer = setTimeout(() => {
        if (!this.running || gen !== this._sessionGen || this.avccLive) return;
        this.fallbackToMJPEG('upgrade-timeout');
      }, Math.min(this.firstFrameTimeoutMs, 8000));
      this._demuxer = new AVCCDemuxer({
        onDescription: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') {
            this._handleDescription(payload).catch((e) => this._onDecoderError(e));
          }
        },
        onKeyframe: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleChunk('key', payload);
        },
        onDelta: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleChunk('delta', payload);
        },
        onSeed: (payload) => {
          if (this.running && gen === this._sessionGen && this.mode !== 'mjpeg') this._handleSeed(payload);
        },
        onError: (err) => {
          this._reportError('AVCC 流解析错误: ' + (err && err.message ? err.message : err), false);
        },
      });
      this._abortStream();
      this._openAvccStream(this._avccStreamUrl(), gen).catch((err) => {
        if (!this.running || gen !== this._sessionGen) return;
        if (err && err.name === 'AbortError') return;
        this.fallbackToMJPEG('avcc-stream-error: ' + ((err && err.message) || err));
      });
    }

    switchToMJPEG(reason) {
      this.fallbackToMJPEG(reason);
    }

    _setMjpegSrc() {
      const w = this._targetStreamWidth();
      const url = this._baseUrl + '/devices/' + encodeURIComponent(this._udid) + '/stream.mjpeg?token=' + encodeURIComponent(this._token || '') + '&w=' + w + '&fps=30';
      try { this.img.src = url; } catch (_) {}
    }

    _stopMjpegImg() {
      try {
        this.img.removeAttribute('src');
        this.img.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
      } catch (_) {}
    }

    _mjpegWatchdogStart() {
      if (this._mjpegRetryTimer) clearTimeout(this._mjpegRetryTimer);
      if (this._mjpegBound) return;
      this._mjpegBound = true;
      this.img.addEventListener('error', () => {
        if (!this.running || this.mode !== 'mjpeg') return;
        this.connected = false;
        if (this._mjpegRetryTimer) clearTimeout(this._mjpegRetryTimer);
        this._mjpegRetryTimer = setTimeout(() => {
          if (!this.running || this.mode !== 'mjpeg') return;
          this._setMjpegSrc();
        }, 2000);
      });
      this.img.addEventListener('load', () => {
        if (this.mode === 'mjpeg') this.connected = true;
      });
    }

    async _handleDecodedConfigCheck(config) {
      try {
        const r = await VideoDecoder.isConfigSupported(config);
        return !!(r && r.supported);
      } catch (_) {
        return false;
      }
    }

    async _handleDescription(payload) {
      const desc = payload.slice ? payload.slice() : new Uint8Array(payload);
      if (this.decoderConfigured && this.decoder && this.description && this.mode === 'avcc' && desc.length === this.description.length) {
        let same = true;
        for (let i = 0; i < desc.length; i++) { if (desc[i] !== this.description[i]) { same = false; break; } }
        if (same) return;
      }
      this.description = desc;
      this.codec = codecFromDescription(desc);
      await this._configureH264(this.codec, desc, true);
    }

    async _configureH264(codec, desc, allowHw) {
      if (!this.running || this.mode === 'mjpeg') return;
      const gen = this._sessionGen;
      const cfgGen = ++this._cfgGen;
      this._closeDecoder();
      const candidates = [];
      candidates.push({ codec, description: desc, hardwareAcceleration: 'prefer-software' });
      if (allowHw) {
        candidates.push({ codec, description: desc, hardwareAcceleration: 'prefer-hardware' });
      }
      candidates.push({ codec, description: desc });

      let chosen = null;
      for (const cfg of candidates) {
        if (cfgGen !== this._cfgGen || !this.running || this.mode === 'mjpeg' || gen !== this._sessionGen) return;
        if (typeof VideoDecoder.isConfigSupported !== 'function' || (await this._handleDecodedConfigCheck(cfg))) {
          chosen = cfg;
          break;
        }
      }
      if (!chosen) {
        this.fallbackToMJPEG('h264-config-unsupported');
        return;
      }
      if (cfgGen !== this._cfgGen || !this.running || gen !== this._sessionGen || this.mode === 'mjpeg') return;

      try {
        const decoder = new VideoDecoder({
          output: (frame) => this._onFrame(frame),
          error: (err) => this._onDecoderError(err),
        });
        this.decoder = decoder;
        decoder.configure(chosen);
        this.decoderConfigured = true;
        this.sawKeyframe = false;
        this._waitingKey = false;
        this.mode = 'avcc';
        this._emitMode('h264-configured');

        const pending = this._pendingChunks.slice();
        this._pendingChunks.length = 0;
        let startedWithKey = false;
        for (const item of pending) {
          if (item.kind === 'key') startedWithKey = true;
          if (!startedWithKey) continue;
          this._feedChunk(item.kind, item.data);
        }
      } catch (err) {
        this._onDecoderError(err);
      }
    }

    _handleChunk(kind, payload) {
      if (!this.running || this.mode === 'mjpeg' || this.mode === 'none') return;
      if (!this.decoder || !this.decoderConfigured || this.decoder.state !== 'configured') {
        if (kind === 'key') {
          this._pendingChunks.length = 0;
          this._pushPending(kind, payload);
        } else if (this._pendingChunks.length > 0) {
          this._pushPending(kind, payload);
        }
        return;
      }
      this._feedChunk(kind, payload);
    }

    _pushPending(kind, payload) {
      const data = payload.slice ? payload.slice() : new Uint8Array(payload);
      if (this._pendingChunks.length >= 60) {
        this._pendingChunks.length = 0;
        if (kind !== 'key') return;
      }
      this._pendingChunks.push({ kind, data });
    }

    _feedChunk(kind, payload) {
      const decoder = this.decoder;
      if (!decoder || decoder.state !== 'configured' || !this.decoderConfigured) return;
      if (kind === 'delta') {
        if (!this.sawKeyframe || this._waitingKey) {
          this.droppedFrames += 1;
          this._requestKeyframeThrottled();
          return;
        }
        if (decoder.decodeQueueSize > 16) {
          this._waitingKey = true;
          this.droppedFrames += 1;
          this._requestKeyframeThrottled();
          return;
        }
        this._consecutiveDrops = 0;
      } else {
        this.sawKeyframe = true;
        this._waitingKey = false;
        this._consecutiveDrops = 0;
      }

      let tsUs = Math.max(0, Math.round((performance.now() - this._t0Perf) * 1000));
      if (tsUs <= this._lastTsUs) tsUs = this._lastTsUs + 1;
      this._lastTsUs = tsUs;
      try {
        const chunk = new EncodedVideoChunk({ type: kind, timestamp: tsUs, data: payload });
        decoder.decode(chunk);
      } catch (err) {
        this._onDecoderError(err);
      }
    }

    _recoverDecoder() {
      if (!this.running || this.mode !== 'avcc' || !this.description) return;
      this._requestKeyframe();
      const codec = this.codec || DEFAULT_CODEC;
      this._configureH264(codec, this.description, !this._triedSoftwareFallback).catch((e) => this._onDecoderError(e));
    }

    _requestKeyframeThrottled() {
      const now = performance.now();
      if (this._lastKeyReqAt && now - this._lastKeyReqAt < 1000) return;
      this._lastKeyReqAt = now;
      this._requestKeyframe();
    }

    _requestKeyframe() {
      if (!this._baseUrl || !this._udid) return;
      const url = this._baseUrl + '/devices/' + encodeURIComponent(this._udid) + '/input?token=' + encodeURIComponent(this._token || '');
      try {
        const ac = new AbortController();
        const timer = setTimeout(() => { try { ac.abort(); } catch (_) {} }, 4000);
        fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
          body: JSON.stringify({ type: 'request_keyframe' }),
          signal: ac.signal,
        }).then(() => { clearTimeout(timer); }, () => { clearTimeout(timer); });
      } catch (_) {}
    }

    _onDecoderError(err) {
      if (!this.running || this.mode === 'mjpeg') return;
      const msg = (err && err.message) ? err.message : String(err || 'decoder error');
      this._reportError('H.264 解码器错误: ' + msg, false);
      if (!this._triedSoftwareFallback && this.description && this.codec) {
        this._triedSoftwareFallback = true;
        this.decoderConfigured = false;
        this.sawKeyframe = false;
        const codec = this.codec;
        const desc = this.description;
        this._configureH264(codec, desc, false).then(() => {
          if (this.decoderConfigured) this._requestKeyframe();
        }).catch(() => this.fallbackToMJPEG('decoder-error'));
      } else {
        this.fallbackToMJPEG('decoder-error');
      }
    }

    _handleSeed(payload) {
      this._lastDataAt = Date.now();
      if (this.avccLive || !this.running || (this.mode === 'mjpeg' && !this._mjpegCovering)) return;
      if (this._mjpegCovering) return;
      try {
        const blob = new Blob([payload], { type: 'image/jpeg' });
        const url = URL.createObjectURL(blob);
        this._revokeSeedUrl();
        this._seedBlobUrl = url;
        this.img.style.display = 'block';
        this.canvas.style.visibility = 'visible';
        if (!this.mode || this.mode === 'none') {
          this.mode = 'avcc';
          this._emitMode('jpeg-seed');
        }
        this.img.src = url;
      } catch (e) {
        this._reportError('Seed 图解析失败: ' + (e.message || e), false);
      }
    }

    _onFrame(frame) {
      try {
        if (!this.running || this.mode === 'mjpeg' || this.mode === 'none') return;
        const w = frame.displayWidth || frame.codedWidth || 0;
        const h = frame.displayHeight || frame.codedHeight || 0;
        if (w > 0 && h > 0 && (this.canvas.width !== w || this.canvas.height !== h)) {
          this.canvas.width = w;
          this.canvas.height = h;
          this.videoW = w;
          this.videoH = h;
          this.fit();
          safeCall(this.opts.onResize, w, h, this);
        } else if (!this.videoW && w > 0) {
          this.videoW = w;
          this.videoH = h;
          this.fit();
        }
        if (!this._ctx) this._ctx = this.canvas.getContext('2d', { alpha: false, desynchronized: true }) || this.canvas.getContext('2d');
        if (this._ctx) this._ctx.drawImage(frame, 0, 0);
        this.framesDecoded += 1;
        this.framesRendered += 1;
        this.connected = true;
        this._consecutiveDrops = 0;
        if (!this.avccLive) {
          this.avccLive = true;
          this.firstFrameRendered = true;
          this._mjpegCovering = false;
          this._avccUpgradeAttempts = 0;
          if (this._avccUpgradeTimer) { clearTimeout(this._avccUpgradeTimer); this._avccUpgradeTimer = null; }
          if (this._firstFrameTimer) { clearTimeout(this._firstFrameTimer); this._firstFrameTimer = null; }
          this._revokeSeedUrl();
          this.img.style.display = 'none';
          this._stopMjpegImg();
          this.canvas.style.visibility = 'visible';
          this._emitMode('decoding');
          safeCall(this.opts.onFirstFrame, this);
        }
        safeCall(this.opts.onFrame, this);
      } catch (e) {
        this._reportError('VideoFrame 渲染失败: ' + (e.message || e), false);
      } finally {
        try { frame.close(); } catch (_) {}
      }
    }

    getActiveDisplayElement() {
      if (this.mode === 'mjpeg') return this.img;
      if (!this.avccLive && this.img.style.display !== 'none' && this.img.naturalWidth > 0) return this.img;
      return this.canvas;
    }

    getVideoRect() {
      return this.getActiveDisplayElement().getBoundingClientRect();
    }

    getCanvasDataURL() {
      try {
        if (this.mode === 'mjpeg' || (!this.avccLive && this.img.style.display !== 'none')) {
          if (this.img.naturalWidth > 0 && this.img.naturalHeight > 0) {
            const c = document.createElement('canvas');
            c.width = this.img.naturalWidth;
            c.height = this.img.naturalHeight;
            const ctx = c.getContext('2d');
            ctx.drawImage(this.img, 0, 0);
            return c.toDataURL('image/png');
          }
          return null;
        }
        if (this.canvas.width > 0 && this.canvas.height > 0 && (this.firstFrameRendered || this.framesDecoded > 0)) {
          return this.canvas.toDataURL('image/png');
        }
        return null;
      } catch (_) {
        return null;
      }
    }
  }

  class InputSender {
    constructor(opts) {
      const o = opts || {};
      this.url = o.url || o.baseUrl || null;
      this.token = o.token || '';
      this.udid = o.udid || null;
      this.enabled = true;
      this.moveIntervalMs = typeof o.moveIntervalMs === 'number' ? o.moveIntervalMs : 16;
      this.onRtt = o.onRtt || null;
      this.onError = o.onError || null;
      this.rttMs = 0;

      this.queue = [];
      this._pendingMove = null;
      this._running = false;
      this._gen = 0;
      this._lastMoveSentAt = 0;
      this._sleepTimer = null;
      this._sleepResolve = null;
      this._errCount = 0;
      this._lastErrNotice = 0;

      this.wsEnabled = o.ws !== false;
      this.wsConnected = false;
      this._ws = null;
      this._wsUrlActive = '';
      this._wsTimer = null;
      this._wsRetry = 0;
      this._wsPingTimer = null;
      this._wsMoveTimer = null;
      this._wsMovePending = null;
      this._wsMoveLastSentAt = 0;
      this._lastWSTransportAt = 0;
    }

    setTarget(info, udid) {
      if (info && typeof info === 'object') {
        if (info.url !== undefined) this.url = info.url;
        if (info.token !== undefined) this.token = info.token || '';
        if (udid || info.udid) this.udid = udid || info.udid;
      } else if (typeof info === 'string') {
        this.url = info;
      }
      if (udid && typeof info !== 'string') this.udid = udid;
      if (this._wsEndpoint && this._wsUrlActive && this._wsUrlActive !== this.wsEndpoint) {
        this._closeWs(false);
      }
      this._ensureWs();
    }

    get wsEndpoint() {
      if (!this.url || !this.udid) return null;
      const base = String(this.url).replace(/\/+$/, '').replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:');
      return base + '/ws/input?udid=' + encodeURIComponent(this.udid) + '&token=' + encodeURIComponent(this.token || '');
    }

    _ensureWs() {
      if (this._destroyed || !this.wsEnabled || !this.enabled) return;
      const ep = this.wsEndpoint;
      if (!ep || typeof WebSocket !== 'function') return;
      if (this._ws && (this._ws.readyState === 0 || this._ws.readyState === 1) && this._wsUrlActive === ep) return;
      if (this._wsTimer) { clearTimeout(this._wsTimer); this._wsTimer = null; }
      this._closeWs(false);
      let ws = null;
      try { ws = new WebSocket(ep); } catch (_) { this._scheduleWsReconnect(); return; }
      this._ws = ws;
      this._wsUrlActive = ep;
      ws.onopen = () => {
        if (this._ws !== ws) return;
        this.wsConnected = true;
        this._wsRetry = 0;
        if (this._wsPingTimer) clearInterval(this._wsPingTimer);
        this._wsPingTimer = setInterval(() => {
          if (this._ws === ws && ws.readyState === 1) {
            try { ws.send(JSON.stringify({ type: 'ping' })); } catch (_) {}
          }
        }, 15000);
      };
      ws.onclose = () => {
        if (ws._xcStale) return;
        if (this._ws === ws) {
          this.wsConnected = false;
          this._ws = null;
          if (this._wsPingTimer) { clearInterval(this._wsPingTimer); this._wsPingTimer = null; }
        }
        this._scheduleWsReconnect();
      };
      ws.onerror = () => {
        try { ws.close(); } catch (_) {}
      };
    }

    _scheduleWsReconnect() {
      if (this._destroyed || !this.enabled || !this.wsEnabled || this._wsTimer) return;
      const delay = Math.min(4000, 400 * Math.pow(2, Math.min(this._wsRetry++, 4)));
      this._wsTimer = setTimeout(() => { this._wsTimer = null; this._ensureWs(); }, delay);
    }

    _closeWs(scheduleReconnect) {
      const old = this._ws;
      this._ws = null;
      this.wsConnected = false;
      if (this._wsPingTimer) { clearInterval(this._wsPingTimer); this._wsPingTimer = null; }
      if (old) {
        old._xcStale = true;
        try { old.onopen = old.onclose = old.onerror = old.onmessage = null; old.close(); } catch (_) {}
      }
      if (scheduleReconnect) this._scheduleWsReconnect();
    }

    _sendWsFrame(body) {
      if (!this.enabled || this._destroyed) return false;
      if (this.wsConnected && this._ws && this._ws.readyState === 1) {
        try {
          this._ws.send(JSON.stringify(body));
          this._lastWSTransportAt = Date.now();
          return true;
        } catch (_) { return false; }
      }
      return false;
    }

    _isRealtimeBody(body) {
      if (!body || typeof body !== 'object') return false;
      const t = body.type;
      return t === 'touches' || t === 'multitouch' || t === 'touch' || t === 'scroll';
    }

    _dropQueuedRealtime() {
      if (!this.queue.length) return;
      const keep = [];
      for (const item of this.queue) {
        if (item && item.keep) {
          keep.push(item);
        } else if (item && this._isRealtimeBody(item.body)) {
          item.done = true;
          if (typeof item.resolve === 'function') { try { item.resolve(true); } catch (_) {} }
          if (item === this._pendingMove) this._pendingMove = null;
        } else {
          keep.push(item);
        }
      }
      this.queue = keep;
    }

    _dropQueuedScroll() {
      if (!this.queue.length) return;
      const keep = [];
      for (const item of this.queue) {
        if (item && !item.keep && item.body && item.body.type === 'scroll') {
          item.done = true;
          if (typeof item.resolve === 'function') { try { item.resolve(true); } catch (_) {} }
        } else {
          keep.push(item);
        }
      }
      this.queue = keep;
    }

    _hasKeptQueued() {
      for (const item of this.queue) {
        if (item && item.keep) return true;
      }
      return false;
    }

    _cancelWsMove() {
      if (this._wsMoveTimer) { clearTimeout(this._wsMoveTimer); this._wsMoveTimer = null; }
      this._wsMovePending = null;
    }

    _flushWsMove() {
      if (this._wsMoveTimer) { clearTimeout(this._wsMoveTimer); this._wsMoveTimer = null; }
      const b = this._wsMovePending;
      this._wsMovePending = null;
      if (!b || this._destroyed || !this.enabled) return;
      if (this._sendWsFrame(b)) this._wsMoveLastSentAt = performance.now();
    }

    get endpointUrl() {
      if (!this.url || !this.udid) return null;
      const base = String(this.url).replace(/\/+$/, '');
      return base + '/devices/' + encodeURIComponent(this.udid) + '/input?token=' + encodeURIComponent(this.token || '');
    }

    _recordRtt(ms) {
      this.rttMs = this.rttMs > 0 ? this.rttMs * 0.7 + ms * 0.3 : ms;
      safeCall(this.onRtt, this.rttMs);
    }

    async _post(body) {
      const url = this.endpointUrl;
      if (!url || !this.enabled) return false;
      const t0 = performance.now();
      const ac = new AbortController();
      const timer = setTimeout(() => { try { ac.abort(); } catch (_) {} }, 5000);
      try {
        const res = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
          body: JSON.stringify(body),
          signal: ac.signal,
        });
        const ms = performance.now() - t0;
        const txt = await res.text().catch(() => '');
        this._recordRtt(ms);
        let j = null;
        if (txt) {
          try { j = JSON.parse(txt); } catch (_) {}
        }
        const ok = res.ok && !(j && typeof j === 'object' && j.ok === false);
        if (!ok) this._notifyError(new Error((j && j.error) || ('input HTTP ' + res.status)));
        return ok;
      } catch (err) {
        this._notifyError(err);
        return false;
      } finally {
        clearTimeout(timer);
      }
    }

    _notifyError(err) {
      this._errCount += 1;
      const now = Date.now();
      if (now - this._lastErrNotice > 3000) {
        this._lastErrNotice = now;
        safeCall(this.onError, err, this._errCount);
      }
    }

    sendCritical(body) {
      if (this._destroyed) return Promise.resolve(false);
      const t = body && body.type;
      const isTouchFrame = t === 'touches' || t === 'multitouch' || t === 'touch';
      if (isTouchFrame) {
        const isUp = body.down === false || (t === 'touch' && body.action === 'up');
        if (isUp) this._flushWsMove();
        else this._cancelWsMove();
        this._dropQueuedRealtime();
        if (!this._hasKeptQueued() && this._sendWsFrame(body)) return Promise.resolve(true);
        return new Promise((resolve) => {
          this.queue.push({ kind: 'critical', body, keep: true, done: false, resolve });
          this._kick();
        });
      }
      if (this._isRealtimeBody(body)) {
        this._dropQueuedScroll();
        if (!this._hasKeptQueued() && this._sendWsFrame(body)) return Promise.resolve(true);
      }
      return new Promise((resolve) => {
        this.queue.push({ kind: 'critical', body, done: false, resolve });
        this._kick();
      });
    }

    send(body, opts) {
      if (opts && opts.coalesce) return this.sendMove(body);
      return this.sendCritical(body);
    }

    sendMove(body) {
      if (this._destroyed) return;
      if (this.wsConnected && this.enabled && !this._hasKeptQueued()) {
        this._dropQueuedRealtime();
        this._wsMovePending = body;
        if (this._wsMoveTimer) return;
        const wait = Math.max(0, this.moveIntervalMs - (performance.now() - this._wsMoveLastSentAt));
        if (wait <= 1) { this._flushWsMove(); return; }
        this._wsMoveTimer = setTimeout(() => this._flushWsMove(), wait);
        return;
      }
      if (this._pendingMove && !this._pendingMove.done) {
        this._pendingMove.body = body;
        return;
      }
      const entry = { kind: 'move', body, done: false, resolve: null };
      this._pendingMove = entry;
      this.queue.push(entry);
      this._kick();
    }

    sendTap(nx, ny) {
      return this.sendCritical({ type: 'tap', x: clamp01(nx), y: clamp01(ny) });
    }

    sendScroll(dx, dy, x, y) {
      const body = { type: 'scroll', dx: Number(dx) || 0, dy: Number(dy) || 0 };
      if (typeof x === 'number' && Number.isFinite(x)) body.x = clamp01(x);
      if (typeof y === 'number' && Number.isFinite(y)) body.y = clamp01(y);
      return this.sendCritical(body);
    }

    sendKey(usage, down) {
      return this.sendCritical({ type: 'key', usage: Number(usage) & 0xffff, ...(down !== undefined ? { down: !!down } : {}) });
    }

    sendText(text) {
      return this.sendCritical({ type: 'text', text: String(text) });
    }

    sendButton(button, extra) {
      return this.sendCritical(Object.assign({ type: 'button', button: String(button) }, extra || {}));
    }

    _sleepInterruptible(ms) {
      return new Promise((resolve) => {
        this._sleepResolve = resolve;
        this._sleepTimer = setTimeout(() => {
          this._sleepTimer = null;
          this._sleepResolve = null;
          resolve();
        }, ms);
      });
    }

    _interruptSleep() {
      if (this._sleepTimer) {
        clearTimeout(this._sleepTimer);
        this._sleepTimer = null;
      }
      if (this._sleepResolve) {
        const r = this._sleepResolve;
        this._sleepResolve = null;
        r();
      }
    }

    reset() {
      this._gen += 1;
      this._cancelWsMove();
      this._interruptSleep();
      const pending = this.queue.splice(0);
      this._pendingMove = null;
      for (const item of pending) {
        item.done = true;
        if (typeof item.resolve === 'function') {
          try { item.resolve(false); } catch (_) {}
        }
      }
    }

    destroy() {
      this._destroyed = true;
      this.reset();
      if (this._wsTimer) { clearTimeout(this._wsTimer); this._wsTimer = null; }
      this._closeWs(false);
      this.url = null;
      this.udid = null;
    }

    _kick() {
      if (this._running || this._destroyed) return;
      this._running = true;
      Promise.resolve(this._loop()).catch(() => { this._running = false; });
    }

    async _loop() {
      const gen = this._gen;
      try {
        while (this.queue.length > 0 && !this._destroyed) {
          if (gen !== this._gen) break;
          if (!this.enabled || !this.endpointUrl) {
            const dropped = this.queue.splice(0);
            this._pendingMove = null;
            for (const item of dropped) {
              item.done = true;
              if (item.resolve) { try { item.resolve(false); } catch (_) {} }
            }
            break;
          }
          const head = this.queue[0];
          if (head.kind === 'move') {
            const now = performance.now();
            const wait = this.moveIntervalMs - (now - this._lastMoveSentAt);
            if (this._lastMoveSentAt > 0 && wait > 0) {
              await this._sleepInterruptible(Math.min(wait, this.moveIntervalMs + 10));
            }
            if (gen !== this._gen || this._destroyed) break;
          }
          const item = this.queue.shift();
          item.done = true;
          if (item === this._pendingMove) this._pendingMove = null;
          if (item.kind === 'move') this._lastMoveSentAt = performance.now();
          const ok = await this._post(item.body);
          if (item.resolve) {
            try { item.resolve(ok); } catch (_) {}
          }
        }
      } catch (e) {
        this._notifyError(e);
      } finally {
        this._running = false;
        if (this.queue.length > 0 && !this._destroyed) this._kick();
      }
    }
  }

  const HID_KEYMAP = Object.create(null);
  for (let i = 0; i < 26; i++) {
    HID_KEYMAP['Key' + String.fromCharCode(65 + i)] = 0x04 + i;
  }
  for (let i = 1; i <= 9; i++) {
    HID_KEYMAP['Digit' + i] = 0x1e + (i - 1);
  }
  HID_KEYMAP['Digit0'] = 0x27;
  Object.assign(HID_KEYMAP, {
    Enter: 0x28, NumpadEnter: 0x28, Escape: 0x29, Backspace: 0x2a, Tab: 0x2b, Space: 0x2c,
    Minus: 0x2d, Equal: 0x2e, BracketLeft: 0x2f, BracketRight: 0x30, Backslash: 0x31,
    Semicolon: 0x33, Quote: 0x34, Backquote: 0x35, Comma: 0x36, Period: 0x37, Slash: 0x38,
    CapsLock: 0x39,
    F1: 0x3a, F2: 0x3b, F3: 0x3c, F4: 0x3d, F5: 0x3e, F6: 0x3f,
    F7: 0x40, F8: 0x41, F9: 0x42, F10: 0x43, F11: 0x44, F12: 0x45,
    PrintScreen: 0x46, ScrollLock: 0x47, Pause: 0x48, Insert: 0x49, Home: 0x4a, PageUp: 0x4b,
    Delete: 0x4c, End: 0x4d, PageDown: 0x4e,
    ArrowRight: 0x4f, ArrowLeft: 0x50, ArrowDown: 0x51, ArrowUp: 0x52,
    NumLock: 0x53, NumpadDivide: 0x54, NumpadMultiply: 0x55, NumpadSubtract: 0x56,
    NumpadAdd: 0x57, Numpad1: 0x59, Numpad2: 0x5a, Numpad3: 0x5b, Numpad4: 0x5c,
    Numpad5: 0x5d, Numpad6: 0x5e, Numpad7: 0x5f, Numpad8: 0x60, Numpad9: 0x61,
    Numpad0: 0x62, NumpadDecimal: 0x63, IntlBackslash: 0x64, ContextMenu: 0x65,
  });

  function codeToUsage(code) {
    return HID_KEYMAP[code] || 0;
  }

  function isPureModifierCode(code) {
    return code === 'ShiftLeft' || code === 'ShiftRight' ||
      code === 'ControlLeft' || code === 'ControlRight' ||
      code === 'AltLeft' || code === 'AltRight' ||
      code === 'MetaLeft' || code === 'MetaRight';
  }

  class KeyboardController {
    constructor(sender) {
      this.sender = sender;
      this.pressed = new Map();
      this.shiftCodes = new Set();
      this.shiftUsageDown = false;
    }

    keyDown(e) {
      const code = e.code || '';
      if (isPureModifierCode(code)) {
        if (code === 'ShiftLeft' || code === 'ShiftRight') {
          this.shiftCodes.add(code);
          this._syncShift(true);
        }
        return true;
      }
      const usage = codeToUsage(code);
      if (!usage) return false;
      this._syncShift(!!e.shiftKey || this.shiftCodes.size > 0);
      this.pressed.set(code, usage);
      this.sender.sendKey(usage, true).catch(() => {});
      return true;
    }

    keyUp(e) {
      const code = e.code || '';
      let handled = false;
      if (this.pressed.has(code)) {
        const usage = this.pressed.get(code);
        this.pressed.delete(code);
        this.sender.sendKey(usage, false).catch(() => {});
        handled = true;
      }
      if (isPureModifierCode(code)) {
        if (code === 'ShiftLeft' || code === 'ShiftRight') {
          this.shiftCodes.delete(code);
          if (this.shiftCodes.size === 0 || !e.shiftKey) {
            this._syncShift(false);
          }
        }
        handled = true;
      } else if (this.shiftUsageDown && !e.shiftKey && this.shiftCodes.size === 0) {
        this._syncShift(false);
      }
      return handled;
    }

    _syncShift(want) {
      if (want && !this.shiftUsageDown) {
        this.shiftUsageDown = true;
        this.sender.sendKey(0xe1, true).catch(() => {});
      } else if (!want && this.shiftUsageDown) {
        this.shiftUsageDown = false;
        this.sender.sendKey(0xe1, false).catch(() => {});
      }
    }

    releaseAll() {
      for (const [, usage] of this.pressed) {
        try { this.sender.sendKey(usage, false); } catch (_) {}
      }
      this.pressed.clear();
      this.shiftCodes.clear();
      if (this.shiftUsageDown) {
        try { this.sender.sendKey(0xe1, false); } catch (_) {}
      }
      this.shiftUsageDown = false;
    }
  }

  class TouchController {
    constructor(sender) {
      this.sender = sender;
      this.activePointers = new Map();
      this.lastKnownFingers = [];
      this._maxOrder = 0;
    }

    _allocSlot() {
      const used = new Set();
      for (const entry of this.activePointers.values()) {
        used.add(entry.slot);
        if (entry.mirror) used.add(entry.mirror.slot);
      }
      for (let s = 1; s <= 5; s++) {
        if (!used.has(s)) return s;
      }
      return 1;
    }

    _snapshot() {
      const out = [];
      const entries = Array.from(this.activePointers.values()).sort((a, b) => a.firstOrder - b.firstOrder);
      for (const e of entries) {
        out.push({ slot: e.slot, x: clamp01(e.x), y: clamp01(e.y) });
        if (e.mirror) out.push({ slot: e.mirror.slot, x: clamp01(e.mirror.x), y: clamp01(e.mirror.y) });
      }
      out.sort((a, b) => a.slot - b.slot);
      return out;
    }

    _sendNow(fingers, down) {
      const body = { type: 'touches', down: !!down, fingers: fingers.map((f) => ({ slot: f.slot, x: f.x, y: f.y })) };
      return this.sender.sendCritical(body).catch(() => false);
    }

    _sendMove(fingers) {
      const body = { type: 'touches', down: true, fingers: fingers.map((f) => ({ slot: f.slot, x: f.x, y: f.y })) };
      this.sender.sendMove(body);
    }

    down(pointerId, x, y, opts) {
      const nx = clamp01(x);
      const ny = clamp01(y);
      const existing = this.activePointers.get(pointerId);
      if (existing) return this.move(pointerId, x, y);
      const slot = this._allocSlot();
      const entry = {
        id: pointerId,
        slot,
        x: nx,
        y: ny,
        firstOrder: this.activePointers.size === 0 ? 0 : (this._maxOrder || 0) + 1,
        mirror: null,
        center: null,
      };
      this._maxOrder = entry.firstOrder;
      if (opts && opts.altKey && this.activePointers.size === 0) {
        const dx = nx > 0.22 ? -0.14 : 0.14;
        const cx = clamp01(nx + dx / 2);
        const cy = ny;
        entry.center = { cx, cy };
        entry.mirror = {
          slot: slot === 2 ? 1 : 2,
          x: clamp01(2 * cx - nx),
          y: clamp01(2 * cy - ny),
        };
      }
      this.activePointers.set(pointerId, entry);
      const fingers = this._snapshot();
      if (fingers.length) this.lastKnownFingers = fingers.map((f) => Object.assign({}, f));
      this._sendNow(fingers, true);
      return Promise.resolve(true);
    }

    move(pointerId, x, y) {
      const entry = this.activePointers.get(pointerId);
      if (!entry) return;
      entry.x = clamp01(x);
      entry.y = clamp01(y);
      if (entry.mirror && entry.center) {
        entry.mirror.x = clamp01(2 * entry.center.cx - entry.x);
        entry.mirror.y = clamp01(2 * entry.center.cy - entry.y);
      }
      const fingers = this._snapshot();
      if (fingers.length) this.lastKnownFingers = fingers.map((f) => Object.assign({}, f));
      this._sendMove(fingers);
    }

    up(pointerId, x, y) {
      const entry = this.activePointers.get(pointerId);
      if (!entry) return Promise.resolve(false);
      if (typeof x === 'number' && Number.isFinite(x)) entry.x = clamp01(x);
      if (typeof y === 'number' && Number.isFinite(y)) entry.y = clamp01(y);
      if (entry.mirror && entry.center) {
        entry.mirror.x = clamp01(2 * entry.center.cx - entry.x);
        entry.mirror.y = clamp01(2 * entry.center.cy - entry.y);
      }
      const before = this._snapshot();
      this.activePointers.delete(pointerId);
      const remaining = this._snapshot();
      if (remaining.length > 0) {
        return this._sendNow(remaining, true);
      }
      const finalSnapshot = before.length ? before : this.lastKnownFingers.slice();
      this._maxOrder = 0;
      if (finalSnapshot.length) {
        this.lastKnownFingers = finalSnapshot.map((f) => Object.assign({}, f));
        return this._sendNow(finalSnapshot, false);
      }
      return this._sendNow([], false);
    }

    releaseAll() {
      const snap = this._snapshot();
      this.activePointers.clear();
      this._maxOrder = 0;
      if (snap.length > 0) {
        this.lastKnownFingers = snap.map((f) => Object.assign({}, f));
        this._sendNow(snap, false);
      } else if (this.lastKnownFingers.length > 0) {
        this._sendNow(this.lastKnownFingers, false);
      }
    }
  }

  window.XCSim = {
    version: '1.0.0',
    PROTECTED_UDID,
    TAG_DESCRIPTION,
    TAG_KEYFRAME,
    TAG_DELTA,
    TAG_SEED,
    HID_KEYMAP,
    KEYCODE_TO_HID: HID_KEYMAP,
    codeToUsage,
    codeToHID: codeToUsage,
    isPureModifierCode,
    clamp01,
    toHex,
    codecFromDescription,
    codecStringFromAvcC: codecFromDescription,
    isProtectedDevice,
    httpJson,
    apiRpc,
    rpc: apiRpc,
    isRpcSuccess,
    unwrapPayload,
    looksLikeMissingRoute,
    ensure: () => httpJson('/api/sim/ensure', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', timeoutMs: 35000 }),
    status: () => httpJson('/api/sim/status', { method: 'GET', timeoutMs: 20000 }),
    sleep,
    AVCCDemuxer,
    AvccDemuxer: AVCCDemuxer,
    SimPlayer,
    InputSender,
    TouchController,
    KeyboardController,
  };
})();
