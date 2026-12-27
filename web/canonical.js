"use strict";
/* Deterministic canonical JSON (RFC 8785 subset) matching src/agent_fleet/store.py.
   Keys sorted by UTF-16 code units, minimal escaping, ECMAScript number
   serialization (String(n) is exactly that), reject non-finite / lone surrogates. */
(function (root) {
  function canonString(s) {
    var out = ['"'];
    for (var i = 0; i < s.length; i++) {
      var ch = s[i], code = s.charCodeAt(i);
      if (ch === '"') out.push('\\"');
      else if (ch === "\\") out.push("\\\\");
      else if (code === 0x08) out.push("\\b");
      else if (code === 0x0C) out.push("\\f");
      else if (code === 0x0A) out.push("\\n");
      else if (code === 0x0D) out.push("\\r");
      else if (code === 0x09) out.push("\\t");
      else if (code < 0x20) out.push("\\u" + ("0000" + code.toString(16)).slice(-4));
      else out.push(ch);
    }
    out.push('"');
    return out.join("");
  }
  function utf16beBytes(s) {
    /* compare by UTF-16 code units without Buffer */
    var codes = [];
    for (var i = 0; i < s.length; i++) codes.push(s.charCodeAt(i));
    return codes;
  }
  function cmpUtf16(a, b) {
    var n = Math.min(a.length, b.length);
    for (var i = 0; i < n; i++) {
      var d = a.charCodeAt(i) - b.charCodeAt(i);
      if (d) return d;
    }
    return a.length - b.length;
  }
  function canonical(obj) {
    if (obj === null) return "null";
    if (obj === true) return "true";
    if (obj === false) return "false";
    var t = typeof obj;
    if (t === "number") {
      if (!isFinite(obj)) throw new Error("non-finite number");
      if (Object.is(obj, -0)) return "0";
      return String(obj);
    }
    if (t === "string") {
      for (var i = 0; i < obj.length; i++) {
        var c = obj.charCodeAt(i);
        if (c >= 0xD800 && c <= 0xDFFF) {
          var lo = obj.charCodeAt(i + 1);
          if (c >= 0xDC00) throw new Error("lone surrogate");
          if (!(lo >= 0xDC00 && lo <= 0xDFFF)) throw new Error("lone surrogate");
          i++;
        }
      }
      return canonString(obj);
    }
    if (Array.isArray(obj)) return "[" + obj.map(canonical).join(",") + "]";
    if (t === "object") {
      var keys = Object.keys(obj).sort(cmpUtf16);
      return "{" + keys.map(function (k) { return canonString(k) + ":" + canonical(obj[k]); }).join(",") + "}";
    }
    throw new Error("unsupported type: " + t);
  }
  function sha256Hex(text) {
    /* Synchronous SHA-256 over UTF-8 bytes (pure JS, no dependencies). */
    function rotr(x, n) { return (x >>> n) | (x << (32 - n)); }
    var K = [
      0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
    var H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    var bytes = new TextEncoder().encode(text);
    var bitLenHi = Math.floor(bytes.length / 0x20000000), bitLenLo = (bytes.length << 3) >>> 0;
    var paddedLen = (((bytes.length + 9 + 63) >> 6) << 6);
    var msg = new Uint8Array(paddedLen);
    msg.set(bytes); msg[bytes.length] = 0x80;
    var dv = new DataView(msg.buffer);
    dv.setUint32(paddedLen - 4, bitLenLo); dv.setUint32(paddedLen - 8, bitLenHi);
    var w = new Int32Array(64);
    for (var off = 0; off < paddedLen; off += 64) {
      var i;
      for (i = 0; i < 16; i++) w[i] = dv.getInt32(off + i * 4);
      for (i = 16; i < 64; i++) {
        var s0 = rotr(w[i-15],7) ^ rotr(w[i-15],18) ^ (w[i-15] >>> 3);
        var s1 = rotr(w[i-2],17) ^ rotr(w[i-2],19) ^ (w[i-2] >>> 10);
        w[i] = (w[i-16] + s0 + w[i-7] + s1) | 0;
      }
      var a=H[0],b=H[1],c=H[2],d=H[3],e=H[4],f=H[5],g=H[6],h=H[7];
      for (i = 0; i < 64; i++) {
        var S1 = rotr(e,6) ^ rotr(e,11) ^ rotr(e,25);
        var ch = (e & f) ^ (~e & g);
        var t1 = (h + S1 + ch + K[i] + w[i]) | 0;
        var S0 = rotr(a,2) ^ rotr(a,13) ^ rotr(a,22);
        var mj = (a & b) ^ (a & c) ^ (b & c);
        var t2 = (S0 + mj) | 0;
        h=g; g=f; f=e; e=(d+t1)|0; d=c; c=b; b=a; a=(t1+t2)|0;
      }
      H[0]=(H[0]+a)|0; H[1]=(H[1]+b)|0; H[2]=(H[2]+c)|0; H[3]=(H[3]+d)|0;
      H[4]=(H[4]+e)|0; H[5]=(H[5]+f)|0; H[6]=(H[6]+g)|0; H[7]=(H[7]+h)|0;
    }
    return H.map(function (x) { return ("00000000" + (x >>> 0).toString(16)).slice(-8); }).join("");
  }
  function cardHash(card) {
    var shaded = {};
    Object.keys(card).forEach(function (k) {
      if (k !== "card_hash" && k !== "status" && k !== "updated_at") shaded[k] = card[k];
    });
    return "sha256:" + sha256Hex(canonical(shaded));
  }
  var api = { canonical: canonical, sha256Hex: sha256Hex, cardHash: cardHash, _cmpUtf16: cmpUtf16, _utf16beBytes: utf16beBytes };
  root.AgentFleetCanonical = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
