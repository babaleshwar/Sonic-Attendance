/* SonicAttend acoustic codec: FSK tone frames that carry a 4-digit hex token.
 * Frame = SYNC tone + 4 hex digits + 1 check digit, 100 ms per symbol.
 * Shared by the lecturer console (encoder) and the student page (decoder).
 * Same code as the Sound Lab that was tested on phones. */
(function (global) {
"use strict";
const BANDS = {
  ultra:   {label:"Ultrasonic 17.5 to 19.3 kHz",      base:17650, step:110, sync:17500, view:[17000,20000]},
  near:    {label:"Near-ultrasonic 15.5 to 17.8 kHz", base:15500, step:125, sync:17800, view:[14500,18500]},
  audible: {label:"Audible fallback 3.0 to 5.3 kHz",  base:3000,  step:125, sync:5300,  view:[2500,6000]}
};
const SYM_MS = 100, TONE_MS = 90, EDGE_MS = 8;
const symFreq = (b,i) => i === 16 ? b.sync : b.base + b.step * i;
const checksum = d => (d[0]+d[1]+d[2]+d[3]) & 15;
const hex = n => n.toString(16).toUpperCase();
const parseCode = s => /^[0-9a-f]{4}$/i.test(s) ? s.split("").map(c => parseInt(c,16)) : null;
function addTone(out, sr, startSample, f, ms, amp, edgeMs){
  const n = Math.round(sr*ms/1000), e = Math.max(1, Math.round(sr*edgeMs/1000)), w = 2*Math.PI*f/sr;
  for (let i=0;i<n;i++){
    let env = 1;
    if (i < e) env = 0.5*(1-Math.cos(Math.PI*i/e));
    else if (i > n-e) env = 0.5*(1-Math.cos(Math.PI*(n-i)/e));
    const k = startSample+i; if (k < out.length) out[k] += amp*env*Math.sin(w*i);
  }
}
function renderFrame(sr, band, digits, amp, totalMs){
  const syms = [16, ...digits, checksum(digits)];
  const out = new Float32Array(Math.round(sr*(totalMs || syms.length*SYM_MS)/1000));
  syms.forEach((s,k) => addTone(out, sr, Math.round(sr*k*SYM_MS/1000), symFreq(band,s), TONE_MS, amp, EDGE_MS));
  return out;
}
const WIN_MS = 40, HOP_MS = 10, RATIO = 3.0, AMIN = 0.00003;
class FskDecoder {
  constructor(sr, band, onFrame){
    this.sr = sr; this.band = band; this.onFrame = onFrame;
    this.win = Math.round(sr*WIN_MS/1000); this.hop = Math.round(sr*HOP_MS/1000);
    this.ringN = Math.ceil(sr*4); this.ring = new Float32Array(this.ringN);
    this.total = 0; this.nextEnd = this.win;
    this.hann = new Float32Array(this.win); let s = 0;
    for (let i=0;i<this.win;i++){ this.hann[i] = 0.5*(1-Math.cos(2*Math.PI*i/(this.win-1))); s += this.hann[i]; }
    this.winSum = s; this.tmp = new Float32Array(this.win);
    this.coeff = []; for (let i=0;i<17;i++) this.coeff.push(2*Math.cos(2*Math.PI*symFreq(band,i)/sr));
    this.hops = []; this.run = null; this.pending = [];
  }
  push(chunk){
    for (let i=0;i<chunk.length;i++){ this.ring[this.total % this.ringN] = chunk[i]; this.total++; }
    while (this.total >= this.nextEnd){ this.step(this.nextEnd); this.nextEnd += this.hop; }
  }
  step(endAbs){
    const st = endAbs - this.win;
    for (let i=0;i<this.win;i++) this.tmp[i] = this.ring[(st+i) % this.ringN]*this.hann[i];
    const amps = new Float32Array(17);
    for (let k=0;k<17;k++){
      const c = this.coeff[k]; let s1=0, s2=0;
      for (let i=0;i<this.win;i++){ const s0 = this.tmp[i] + c*s1 - s2; s2 = s1; s1 = s0; }
      amps[k] = 2*Math.sqrt(Math.max(0, s1*s1 + s2*s2 - c*s1*s2))/this.winSum;
    }
    const sorted = Array.from(amps).sort((a,b)=>a-b), med = sorted[8];
    let best = 0; for (let k=1;k<17;k++) if (amps[k] > amps[best]) best = k;
    const dom = amps[best] >= RATIO*med && amps[best] >= AMIN;
    const c = st + this.win/2;
    this.hops.push({c, amps, best, dom});
    while (this.hops.length && this.hops[0].c < c - this.sr*2.5) this.hops.shift();

    const isSync = dom && best === 16;
    if (isSync){
      if (!this.run) this.run = {first:c, last:c, n:0, miss:0};
      this.run.last = c; this.run.n++; this.run.miss = 0;
    } else if (this.run){
      this.run.miss++;
      if (this.run.miss > 1){
        if (this.run.n >= 4) this.pending.push({mid:(this.run.first+this.run.last)/2});
        this.run = null;
      }
    }
    const symLen = this.sr*SYM_MS/1000;
    this.pending = this.pending.filter(p => {
      if (c >= p.mid + symLen*5 + 0.025*this.sr){ this.decode(p, symLen); return false; }
      return true;
    });
  }
  decode(p, symLen){
    const digits = [], snrs = [], peaks = [], noises = []; let ok = true, why = "";
    for (let k=0;k<5;k++){
      const center = p.mid + symLen*(k+1), tol = 0.02*this.sr;
      const sel = this.hops.filter(h => Math.abs(h.c - center) <= tol);
      if (!sel.length){ ok = false; why = "missing audio"; break; }
      const m = new Float32Array(16);
      for (const h of sel) for (let i=0;i<16;i++) m[i] += h.amps[i]/sel.length;
      const sorted = Array.from(m).sort((a,b)=>a-b), med = (sorted[7]+sorted[8])/2;
      let best = 0; for (let i=1;i<16;i++) if (m[i] > m[best]) best = i;
      if (m[best] < 2.8*med || m[best] < AMIN){ ok = false; why = "weak tone"; break; }
      digits.push(best);
      snrs.push(20*Math.log10(m[best]/Math.max(med,1e-9)));
      peaks.push(20*Math.log10(Math.max(m[best],1e-9)));
      noises.push(20*Math.log10(Math.max(med,1e-9)));
    }
    if (!ok){ this.onFrame({fail:true, why}); return; }
    const good = checksum(digits.slice(0,4)) === digits[4];
    const avg = arr => arr.reduce((a,b)=>a+b,0)/arr.length;
    this.onFrame({fail:false, digits:digits.slice(0,4), chk:digits[4], good,
      code:digits.slice(0,4).map(hex).join(""), snr:avg(snrs), peakDb:avg(peaks), noiseDb:avg(noises)});
  }
}

global.SonicCodec = { BANDS, SYM_MS, symFreq, checksum, hex, parseCode, renderFrame, FskDecoder };
})(typeof window !== "undefined" ? window : (typeof global !== "undefined" ? global : this));
