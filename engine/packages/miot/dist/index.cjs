'use strict';

var chunk4SAHSJF7_cjs = require('./chunk-4SAHSJF7.cjs');
require('./chunk-7QIAJWRJ.cjs');
require('./chunk-NBV7OMS2.cjs');
var chunk2XIN2INV_cjs = require('./chunk-2XIN2INV.cjs');
require('./chunk-O6WARVES.cjs');
require('./chunk-GDJCZQM3.cjs');
require('./chunk-BTIFRWSP.cjs');

// src/index.ts
async function getMIoT(config) {
  chunk2XIN2INV_cjs.Debugger.debug = config.debug;
  chunk4SAHSJF7_cjs.Http.timeout = config.timeout ?? chunk4SAHSJF7_cjs.Http.timeout;
  return chunk4SAHSJF7_cjs.getMiService({ service: "miot", ...config });
}
async function getMiNA(config) {
  chunk2XIN2INV_cjs.Debugger.debug = config.debug;
  chunk4SAHSJF7_cjs.Http.timeout = config.timeout ?? chunk4SAHSJF7_cjs.Http.timeout;
  return chunk4SAHSJF7_cjs.getMiService({ service: "mina", ...config });
}

Object.defineProperty(exports, "MIoT", {
  enumerable: true,
  get: function () { return chunk4SAHSJF7_cjs.MIoT; }
});
Object.defineProperty(exports, "MiNA", {
  enumerable: true,
  get: function () { return chunk4SAHSJF7_cjs.MiNA; }
});
exports.getMIoT = getMIoT;
exports.getMiNA = getMiNA;
