"use strict";
// The sign-in intro's music, played live by a small synthesiser (no audio files, no network).
// An original dark cinematic electronic score at 125 bpm in F# minor: a driving sixteenth-note
// synth bass, low brass hits, deep strings and big drums, with the biggest hit on the shatter.
// Browsers only allow sound after a click or key press, so login-intro.js starts it from the
// speaker button (or the first key press once sound is switched on).
window.QHSound = (() => {
  const SPEED = .756;   // the same slower pace as the intro: about 94.5 bpm
  const BEAT = 60 / 125 / SPEED, SIX = BEAT / 4, BAR = BEAT * 4, sec = (x) => x / SPEED;
  let ctx = null, out = null, verb = null, noise = null, voices = [];

  const hz = (m) => 440 * Math.pow(2, (m - 69) / 12);
  function setup() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext; if (!AC) return null;
    ctx = new AC();
    const comp = ctx.createDynamicsCompressor(); comp.threshold.value = -14; comp.ratio.value = 4;
    out = ctx.createGain(); out.gain.value = 0; out.connect(comp); comp.connect(ctx.destination);
    // a small room: a decaying noise impulse
    verb = ctx.createConvolver(); const len = ctx.sampleRate * 2.2, ir = ctx.createBuffer(2, len, ctx.sampleRate);
    for (let c = 0; c < 2; c++) { const d = ir.getChannelData(c); for (let i = 0; i < len; i++) d[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / len, 3); }
    verb.buffer = ir; const wet = ctx.createGain(); wet.gain.value = .22; verb.connect(wet); wet.connect(out);
    noise = ctx.createBuffer(1, ctx.sampleRate * 2, ctx.sampleRate); const nd = noise.getChannelData(0); for (let i = 0; i < nd.length; i++) nd[i] = Math.random() * 2 - 1;
    return ctx;
  }
  const keep = (n, end) => { voices.push(n); n.onended = () => { voices = voices.filter(v => v !== n); }; n.stop(end); };
  function bus(t, gain, send = .3) {   // a gain stage into the mix and the room
    const g = ctx.createGain(); g.gain.setValueAtTime(0, t); g.connect(out);
    if (send) { const s = ctx.createGain(); s.gain.value = send; g.connect(s); s.connect(verb); }
    return g;
  }
  function env(p, t, a, peak, hold, r) { p.setValueAtTime(0, t); p.linearRampToValueAtTime(peak, t + a); p.setValueAtTime(peak, t + a + hold); p.exponentialRampToValueAtTime(.0001, t + a + hold + r); }

  // ---- instruments
  function saws(t, notes, dur, gain, { cents = [-8, 0, 8], a = .02, r = .2, f0 = 400, f1 = 2400, fHold = 1400, q = 1, send = .3, type = "sawtooth" } = {}) {
    const g = bus(t, gain, send), f = ctx.createBiquadFilter(); f.type = "lowpass"; f.Q.value = q; f.connect(g);
    f.frequency.setValueAtTime(f0, t); f.frequency.linearRampToValueAtTime(f1, t + a + .04); f.frequency.linearRampToValueAtTime(fHold, t + Math.max(a + .1, dur * .6));
    env(g.gain, t, a, gain, Math.max(0, dur - a), r);
    for (const m of notes) for (const c of cents) { const o = ctx.createOscillator(); o.type = type; o.frequency.value = hz(m); o.detune.value = c; o.connect(f); o.start(t); keep(o, t + dur + r + .05); }
  }
  const brass = (t, n, d, v) => saws(t, n, d, .11 * v, { cents: [-7, 0, 7], a: .05, r: .25, f0: 260, f1: 2300, fHold: 1100, q: 1.2 });
  const strings = (t, n, d, v) => saws(t, n, d, .07 * v, { cents: [-11, 0, 11], a: .45, r: .7, f0: 900, f1: 1900, fHold: 1700, send: .5 });
  const supersaw = (t, n, d, v) => saws(t, n, d, .045 * v, { cents: [-18, -9, 0, 9, 18], a: .12, r: .5, f0: 1200, f1: 3200, fHold: 2600, send: .45 });
  const synbass = (t, m, d, v) => saws(t, [m, m + 12], d * .9, .12 * v, { cents: [0, 6], a: .005, r: .06, f0: 1400, f1: 1500, fHold: 380, q: 5, send: .05 });
  function sub(t, m, d, v) { const g = bus(t, .3 * v, 0), o = ctx.createOscillator(); o.type = "sine"; o.frequency.value = hz(m); o.connect(g); env(g.gain, t, .03, .3 * v, d, .3); o.start(t); keep(o, t + d + .4); }

  function noiseHit(t, v, { type = "highpass", f = 6000, q = .7, a = .002, d = .06, send = .15, f2 = null } = {}) {
    const s = ctx.createBufferSource(); s.buffer = noise; const fl = ctx.createBiquadFilter(); fl.type = type; fl.frequency.setValueAtTime(f, t); fl.Q.value = q;
    if (f2) fl.frequency.exponentialRampToValueAtTime(f2, t + a + d);
    const g = bus(t, v, send); s.connect(fl); fl.connect(g); env(g.gain, t, a, v, 0, d); s.start(t, Math.random()); keep(s, t + a + d + .1);
  }
  function thump(t, v, f0, f1, d, send = .15) { const g = bus(t, v, send), o = ctx.createOscillator(); o.type = "sine"; o.frequency.setValueAtTime(f0, t); o.frequency.exponentialRampToValueAtTime(f1, t + d * .4); o.connect(g); env(g.gain, t, .003, v, 0, d); o.start(t); keep(o, t + d + .1); }
  const drums = {
    big: (t, v) => { thump(t, .9 * v, 110, 36, 1.1, .35); noiseHit(t, .35 * v, { type: "lowpass", f: 420, d: .35, send: .4 }); },
    punch: (t, v) => { thump(t, .7 * v, 165, 46, .34); noiseHit(t, .08 * v, { f: 3000, d: .01 }); },
    smack: (t, v) => { noiseHit(t, .4 * v, { type: "bandpass", f: 1700, q: .8, d: .2, send: .35 }); thump(t, .25 * v, 210, 150, .09); },
    hat: (t, v) => noiseHit(t, .12 * v, { f: 8500, d: .045, send: .05 }),
    tom: (t, v) => thump(t, .45 * v, 150, 85, .35, .3),
    crash: (t, v) => noiseHit(t, .25 * v, { f: 4200, d: 1.5, send: .4 }),
  };
  const fx = {
    whoosh: (t, d) => noiseHit(t, .35, { type: "bandpass", f: 300, f2: 3500, q: 1.4, a: d * .7, d: d * .5, send: .4 }),
    impact: (t) => { drums.big(t, 1.1); noiseHit(t, .4, { type: "lowpass", f: 1200, d: 1, send: .5 }); },
    boom: (t, d) => { thump(t, .7, 62, 30, d + 1.5, .3); },
    fall: (t, d) => noiseHit(t, .18, { type: "bandpass", f: 2500, f2: 200, q: 1.2, a: .01, d: d, send: .5 }),
    riser: (t, d) => { noiseHit(t, .3, { type: "highpass", f: 400, f2: 7000, a: d, d: .05, send: .4 });
      const g = bus(t, .05, .3), o = ctx.createOscillator(); o.type = "sawtooth"; o.frequency.setValueAtTime(110, t); o.frequency.exponentialRampToValueAtTime(880, t + d); o.connect(g); env(g.gain, t, d, .05, 0, .05); o.start(t); keep(o, t + d + .1); },
    glass: (t) => { for (let i = 0; i < 7; i++) { const g = bus(t, .05, .6), o = ctx.createOscillator(); o.type = "sine"; o.frequency.value = 2200 + Math.random() * 4200; o.connect(g); const s = t + Math.random() * .12; env(g.gain, s, .001, .05, 0, .25 + Math.random() * .5); o.start(s); keep(o, s + .9); }
      noiseHit(t, .15, { f: 5000, d: .3, send: .5 }); },
    hum: (t, d) => { const g = bus(t, .035, .2); for (const f of [55, 110.4]) { const o = ctx.createOscillator(); o.frequency.value = f; o.connect(g); o.start(t); keep(o, t + d + 1); } env(g.gain, t, 1.5, .035, d - 2, 1); },
  };

  // ---- the score: bars of sixteenths, the same as the video's (core b0 | snakes b1-2 | name b3-4 | shatter b5 | sign-in b6-7)
  const ROOT = [30, 26, 33, 28], STR = [[54, 57, 61], [54, 57, 62], [52, 57, 61], [52, 56, 59]], BR = [[42, 49, 54], [38, 45, 50], [45, 52, 57], [40, 47, 52]];
  const IVs = [54, 59, 62], IVb = [35, 42, 47], HOMEs = [54, 57, 61], HOMEb = [42, 49, 54];
  function score() {
    const ev = [], at = (b, s) => b * BAR + s * SIX;
    const note = (b, s, fn, ...args) => ev.push([at(b, s), fn, args]);
    const pat = (b, kind, p, v) => [...p].forEach((c, s) => c !== "." && note(b, s, drums[kind], c === "X" ? v : c === "x" ? v * .7 : v * .25));
    const drive = (b, v) => { for (let s = 0; s < 16; s++) note(b, s, synbass, ROOT[b % 4] + (s % 4 === 3 ? 12 : 0), SIX, s % 4 === 0 ? v : v * .7); };
    const hits = (b, v) => [[0, 3, 1], [6, 2, .8], [10, 4, .9]].forEach(([s, d, k]) => note(b, s, brass, BR[b % 4], d * SIX, v * k));
    // core
    note(0, 0, strings, STR[0], BAR, .4); note(0, 0, sub, 42, BAR, .5); note(0, 8, brass, BR[0], BAR / 2, .5);
    pat(0, "big", "X.......X.......", .8); pat(0, "tom", "............x.x.", .35);
    // snakes
    for (const b of [1, 2]) { note(b, 0, strings, STR[b % 4], BAR, .4); drive(b, .6); hits(b, .5);
      pat(b, "big", "X.......X.......", .8); pat(b, "punch", "X...X...X...X...", .55); pat(b, "hat", "..x...x...x...x.", .25); }
    pat(2, "tom", "........x.x.xxxx", .45);
    // name
    for (const b of [3, 4]) { note(b, 0, strings, STR[b % 4].map(m => m + 12), BAR, .45); note(b, 0, supersaw, STR[b % 4], BAR, .25); drive(b, .65);
      note(b, 0, brass, BR[b % 4], BAR, .55); pat(b, "big", "X.......X.......", .9); pat(b, "punch", "X...X...X...X...", .65);
      pat(b, "smack", "........X.......", .55); pat(b, "hat", "x.xxx.xxx.xxx.xx", .22); }
    pat(4, "tom", "........x.xxXXXX", .55);
    // shatter: the chord the film hasn't heard
    note(5, 2, strings, IVs.map(m => m + 12), BAR - 2 * SIX, .55); note(5, 2, strings, IVs, BAR - 2 * SIX, .55); note(5, 2, brass, IVb, BAR - 2 * SIX, .75);
    note(5, 2, supersaw, IVs, BAR - 2 * SIX, .3); note(5, 2, synbass, 35, BAR - 2 * SIX, .75);
    pat(5, "big", "..X.....X.......", 1); pat(5, "crash", "..X.............", .45);
    // sign-in: home
    note(6, 0, strings, HOMEs, 28 * SIX, .4); note(6, 0, brass, HOMEb, 10 * SIX, .5); note(6, 0, sub, 42, 26 * SIX, .5); note(6, 0, drums.big, .7);
    // effects, on the same clock (scene starts: core 0, name 5 BARS... in seconds)
    ev.push([0, fx.hum, [7.5 * BAR]]);
    ev.push([sec(.02), fx.whoosh, [BEAT]], [sec(.96), fx.impact, []]);
    ev.push([3 * BAR + sec(1.6), fx.riser, [4.3 * BEAT]]);
    const sh = 5 * BAR; ev.push([sh + sec(.24), fx.impact, []], [sh + sec(.24), fx.boom, [2 * BEAT]], [sh + sec(.3), fx.fall, [2 * BEAT]], [sh + sec(.24), fx.glass, []]);
    return ev.sort((x, y) => x[0] - y[0]);
  }
  const EVENTS = [];

  return {
    LENGTH: 7.9 * BAR,
    ready() { return !!(window.AudioContext || window.webkitAudioContext); },   // nothing is built until the first click
    unlock() { if (setup() && ctx.state === "suspended") return ctx.resume(); return Promise.resolve(); },
    running() { return !!ctx && ctx.state === "running"; },
    // Play from `offset` seconds into the intro's clock.
    start(offset = 0) {
      if (!setup()) return;
      this.stop(0);
      if (!EVENTS.length) EVENTS.push(...score());
      const t0 = ctx.currentTime + .05 - offset;
      out.gain.cancelScheduledValues(ctx.currentTime); out.gain.setValueAtTime(.55, ctx.currentTime);
      out.gain.setValueAtTime(.55, Math.max(ctx.currentTime, t0 + this.LENGTH - 1.5)); out.gain.linearRampToValueAtTime(0, Math.max(ctx.currentTime + .1, t0 + this.LENGTH));
      for (const [t, fn, args] of EVENTS) if (t >= offset - .01) fn(t0 + t, ...args);
    },
    stop(fade = .35) {
      if (!ctx) return;
      const now = ctx.currentTime;
      out.gain.cancelScheduledValues(now); out.gain.setValueAtTime(out.gain.value, now); out.gain.linearRampToValueAtTime(0, now + Math.max(.01, fade));
      const end = now + Math.max(.01, fade) + .02; for (const v of voices.slice()) { try { v.stop(end); } catch (_) { /* already stopped */ } }
    },
  };
})();
