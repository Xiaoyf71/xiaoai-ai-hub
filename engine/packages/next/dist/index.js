import { MiMessage } from './chunk-N7W7NYVJ.js';
export { extractNativeAnswer } from './chunk-JPQHRPUD.js';
import { MiSpeaker } from './chunk-24ZPLFYI.js';
import { MiService } from './chunk-QDFX3624.js';
import './chunk-BTZWFDFN.js';
import { ChatBot } from '@mi-gpt/chat';
import { MiGPTEngine } from '@mi-gpt/engine/index';
import { deepMerge, sleep } from '@mi-gpt/utils';

var kDefaultMiGPTConfig = {
  debug: false,
  speaker: {
    heartbeat: 500
  }
};
var MiJiaEngine = class extends MiGPTEngine {
  config = kDefaultMiGPTConfig;
  speaker = MiSpeaker;
  get MiNA() {
    return MiService.MiNA;
  }
  get MiOT() {
    return MiService.MiOT;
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
    await super.start(deepMerge(kDefaultMiGPTConfig, config));
    await MiService.init(this.config);
    console.log("\u2705 \u670D\u52A1\u5DF2\u542F\u52A8...");
    const heartbeat = Math.max(500, this.config.speaker.heartbeat);
    while (this.status === "running") {
      const msg = await MiMessage.fetchNextMessage();
      if (msg) {
        await this.#processMessage(msg);
      }
      await sleep(heartbeat);
    }
  }
  async askAI(msg) {
    const text = await ChatBot.chat(msg);
    return { text };
  }
};
var MiGPT = new MiJiaEngine();

export { MiGPT };
