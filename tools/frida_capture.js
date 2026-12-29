'use strict';
/*
 * frida_capture.js — dump the YoHo client's socket traffic and crypto calls.
 *
 * Use it when the app does certificate pinning (a proxy can't see inside TLS)
 * or when the payload is encrypted before it reaches the socket.
 *
 *   frida -U -f <PACKAGE> -l tools/frida_capture.js
 *   ... run the session: login -> room list -> enter a room ~30s -> leave ...
 *   adb pull /data/local/tmp/yoho_capture.jsonl .
 *   python3 tools/capture_analyze.py yoho_capture.jsonl --source frida
 *
 * What it hooks:
 *   - libc connect()  -> remembers which fds are real sockets (ip:port)
 *   - libc send/recv/write/read -> every byte the app puts on / takes from
 *     a socket, as JSON lines: {"ts":..,"kind":"socket","fd":..,"dir":"c2s","b64":".."}
 *   - javax.crypto.Cipher.doFinal -> plaintext before encryption and
 *     ciphertext after, as: {"ts":..,"kind":"cipher","alg":"..","mode":"ENC|DEC",
 *     "in_b64":"..","out_b64":".."}
 *
 * Output file: /data/local/tmp/yoho_capture.jsonl  (override with OUT_PATH)
 */

var OUT_PATH = '/data/local/tmp/yoho_capture.jsonl';
var MAX_DUMP = 64 * 1024;   // bytes per event

var connected = {};         // fd -> {ip, port}
var cipherMode = {};        // cipher instance hash -> opmode (1=ENCRYPT, 2=DECRYPT)
var fileOut = null;

function now() {
  return Date.now() / 1000.0;
}

function logLine(obj) {
  try {
    if (fileOut === null) {
      var FileOutputStream = Java.use('java.io.FileOutputStream');
      fileOut = FileOutputStream.$new(OUT_PATH, true);
    }
    var bytes = Java.use('java.lang.String').$new(JSON.stringify(obj)).getBytes('UTF-8');
    fileOut.write(bytes);
    fileOut.write(10); // '\n'
  } catch (e) {
    // fall back to send() so nothing is lost
    send(obj);
  }
}

function b64(bytes) {
  var CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  var out = '';
  var len = bytes.length;
  for (var i = 0; i < len; i += 3) {
    var a = bytes[i];
    var b = i + 1 < len ? bytes[i + 1] : 0;
    var c = i + 2 < len ? bytes[i + 2] : 0;
    out += CHARS[a >> 2];
    out += CHARS[((a & 3) << 4) | (b >> 4)];
    out += i + 1 < len ? CHARS[((b & 15) << 2) | (c >> 6)] : '=';
    out += i + 2 < len ? CHARS[c & 63] : '=';
  }
  return out;
}

function dumpBuffer(offset, size) {
  if (size <= 0) return '';
  if (size > MAX_DUMP) size = MAX_DUMP;
  var data = new Uint8Array(offset.readByteArray(size));
  return b64(data);
}

function dumpJavaBytes(jbytes) {
  try {
    if (jbytes === null) return '';
    var arr = Java.array('byte', jbytes);
    var n = arr.length > MAX_DUMP ? MAX_DUMP : arr.length;
    var buf = new Array(n);
    for (var i = 0; i < n; i++) buf[i] = arr[i] & 0xff;
    return b64(buf);
  } catch (e) {
    return '';
  }
}

/* ------------------------------------------------------------------ sockets */

function installConnectHook() {
  var connect = Module.findExportByName(null, 'connect');
  if (!connect) return;
  Interceptor.attach(connect, {
    onEnter: function (args) {
      try {
        var fd = args[0].toInt32();
        var sa = args[1];
        var family = sa.readU16();
        if (family === 2) { // AF_INET
          var port = (sa.add(2).readU8() << 8) | sa.add(3).readU8();
          var ip = [sa.add(4).readU8(), sa.add(5).readU8(), sa.add(6).readU8(), sa.add(7).readU8()].join('.');
          connected[fd] = { ip: ip, port: port };
          logLine({ ts: now(), kind: 'connect', fd: fd, ip: ip, port: port });
        }
      } catch (e) {}
    }
  });
}

function installReadHook(name, hasFlags) {
  var addr = Module.findExportByName(null, name);
  if (!addr) return;
  Interceptor.attach(addr, {
    onEnter: function (args) {
      this.fd = args[0].toInt32();
      this.buf = args[1];
      this.len = args[2].toInt32();
      this.tracked = connected[this.fd] !== undefined;
    },
    onLeave: function (retval) {
      try {
        if (!this.tracked) return;
        var n = retval.toInt32();
        if (n <= 0) return;
        logLine({ ts: now(), kind: 'socket', fd: this.fd, dir: 's2c', b64: dumpBuffer(this.buf, n) });
      } catch (e) {}
    }
  });
}

function installWriteHook(name) {
  var addr = Module.findExportByName(null, name);
  if (!addr) return;
  Interceptor.attach(addr, {
    onEnter: function (args) {
      try {
        var fd = args[0].toInt32();
        if (connected[fd] === undefined) return;
        var size = args[2].toInt32();
        if (size <= 0) return;
        logLine({ ts: now(), kind: 'socket', fd: fd, dir: 'c2s', b64: dumpBuffer(args[1], size) });
      } catch (e) {}
    }
  });
}

function installSocketHooks() {
  installConnectHook();
  installReadHook('recv', true);
  installReadHook('read', false);
  installReadHook('recvfrom', true);
  installWriteHook('send');
  installWriteHook('write');
  installWriteHook('sendto');
}

/* ------------------------------------------------------------------- crypto */

function installCipherHook() {
  var Cipher;
  try {
    Cipher = Java.use('javax.crypto.Cipher');
  } catch (e) {
    return; // not a JVM app / no crypto
  }

  var initOverloads = [
    ['int', 'java.security.Key'],
    ['int', 'java.security.Key', 'java.security.SecureRandom'],
    ['int', 'java.security.Key', 'java.security.spec.AlgorithmParameterSpec'],
    ['int', 'java.security.Key', 'java.security.spec.AlgorithmParameterSpec', 'java.security.SecureRandom']
  ];
  initOverloads.forEach(function (sig) {
    try {
      var ov = Cipher.init.overload.apply(Cipher.init, sig);
      ov.implementation = function () {
        try {
          cipherMode[this.hashCode()] = arguments[0];
        } catch (e) {}
        return ov.call(this, ...arguments);
      };
    } catch (e) {}
  });

  function hookDoFinal(sig) {
    try {
      var ov = Cipher.doFinal.overload.apply(Cipher.doFinal, sig);
      ov.implementation = function () {
        var mode = 0;
        try { mode = cipherMode[this.hashCode()] || 0; } catch (e) {}
        var inB64 = '';
        try {
          if (arguments.length >= 1 && arguments[0] !== null) {
            inB64 = dumpJavaBytes(arguments[0]);
          }
        } catch (e) {}
        var result = ov.apply(this, arguments);
        try {
          var alg = '';
          try { alg = this.getAlgorithm(); } catch (e) {}
          logLine({
            ts: now(),
            kind: 'cipher',
            alg: alg,
            mode: mode === 1 ? 'ENCRYPT' : (mode === 2 ? 'DECRYPT' : 'UNKNOWN'),
            in_b64: inB64,
            out_b64: dumpJavaBytes(result)
          });
        } catch (e) {}
        return result;
      };
    } catch (e) {}
  }

  hookDoFinal(['[B']);
  hookDoFinal(['[B', 'int', 'int']);
  hookDoFinal(['[B', 'int']);
}

/* --------------------------------------------------------------------- main */

setImmediate(function () {
  installSocketHooks();
  installCipherHook();
  send({ kind: 'ready', out: OUT_PATH, pid: Process.id });
});
