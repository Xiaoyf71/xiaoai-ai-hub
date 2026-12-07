'use strict';

var chunkFYCVAGJ4_cjs = require('./chunk-FYCVAGJ4.cjs');
var chunkRIGCVXS7_cjs = require('./chunk-RIGCVXS7.cjs');
var chunk2S2YTBF2_cjs = require('./chunk-2S2YTBF2.cjs');
var chunk4NFIC7L2_cjs = require('./chunk-4NFIC7L2.cjs');
require('./chunk-UOHFW2HR.cjs');
var chat = require('@mi-gpt/chat');
var index = require('@mi-gpt/engine/index');
var utils = require('@mi-gpt/utils');

var kDefaultMiGPTConfig = {
  debug: false,
  speaker: {
    heartbeat: 500
  }
};
var MiJiaEngine = class extends index.MiGPTEngine {
  config = kDefaultMiGPTConfig;
  speaker = chunk2S2YTBF2_cjs.MiSpeaker;
  get MiNA() {
    return chunk4NFIC7L2_cjs.MiService.MiNA;
  }
  get MiOT() {
    return chunk4NFIC7L2_cjs.MiService.MiOT;
  }
  // 轮询消息
  #processing = false;
  async #processMessage(msg) {
    if (this.#processing) return;
    this.#processing = true;
    try {
      await this.onMessage(msg);
    } finally {
      this.#processing = false;
    }
  }
  async start(config) {
    await super.start(utils.deepMerge(kDefaultMiGPTConfig, config));
    await chunk4NFIC7L2_cjs.MiService.init(this.config);
    console.log("\u2705 \u670D\u52A1\u5DF2\u542F\u52A8...");
    const heartbeat = Math.max(500, this.config.speaker.heartbeat);
    while (this.status === "running") {
      const msg = await chunkFYCVAGJ4_cjs.MiMessage.fetchNextMessage();
      if (msg) {
        await this.#processMessage(msg);
      }
      await utils.sleep(heartbeat);
    }
  }
  async askAI(msg) {
    const text = await chat.ChatBot.chat(msg);
    return { text };
  }
};
var MiGPT = new MiJiaEngine();

Object.defineProperty(exports, "extractNativeAnswer", {
  enumerable: true,
  get: function () { return chunkRIGCVXS7_cjs.extractNativeAnswer; }
});
exports.MiGPT = MiGPT;
