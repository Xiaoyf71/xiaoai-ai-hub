'use strict';

var chunkJRHGJSK2_cjs = require('./chunk-JRHGJSK2.cjs');
var utils = require('@mi-gpt/utils');
var string = require('@mi-gpt/utils/string');

var StreamResponse = class _StreamResponse {
  /**
   * 将已有的文字回复转换成分句回复
   */
  static chunk(text, config) {
    const stream = new _StreamResponse(config);
    if (text.length > stream.config.maxReplyLength) {
      stream.write(text);
      stream.flush();
      return stream;
    }
  }
  status = "idle";
  config = {};
  static _globalConfig = {};
  static init(config) {
    _StreamResponse._globalConfig = utils.deepMerge(chunkJRHGJSK2_cjs.kDefaultStreamResponseConfig, config);
  }
  constructor(config) {
    this.config = utils.deepMerge(_StreamResponse._globalConfig, config);
  }
  /**
   * 写入流式响应
   */
  write(_text) {
    if (this.status === "idle") {
      this.status = "responding";
    }
    if (this.status !== "responding") {
      return;
    }
    const text = string.removeEmojis(_text);
    if (!text) {
      return;
    }
    this._batchSubmit(text);
  }
  /**
   * 读取下一个句子分片
   */
  read() {
    if (this._submitCount > 0) {
      this._batchSubmitImmediately();
    }
    const next = this._chunks[this._nextIdx];
    if (next) {
      this._nextIdx++;
    }
    const noMore = this._nextIdx > this._chunks.length - 1 && ["finished", "canceled"].includes(this.status);
    return { next, noMore };
  }
  /**
   * 结束流式响应，返回最终结果
   */
  flush() {
    if (this.status === "canceled") {
      return null;
    }
    if (["idle", "responding"].includes(this.status)) {
      this._batchSubmitImmediately();
      this._forceChunkText();
      this.status = "finished";
    }
    return this._result;
  }
  /**
   * 获取最终结果
   *
   * 如果流式响应未结束，会一直等待直到结束
   */
  async result() {
    while (true) {
      if (this.status === "finished") {
        return this._result;
      }
      if (this.status === "canceled") {
        return null;
      }
      await utils.sleep(10);
    }
  }
  /**
   * 取消流式响应
   *
   * 如果流式响应未结束，会直接返回最终结果
   */
  cancel() {
    if (["idle", "responding"].includes(this.status)) {
      this.status = "canceled";
    }
    return this._result;
  }
  _chunks = [];
  _isFirstSubmit = true;
  _result = "";
  _tempText = "";
  _remainingText = "";
  _nextIdx = 0;
  _forceChunkText() {
    if (this._remainingText) {
      this._write("", { force: true });
    }
  }
  _submitCount = 0;
  _batchSubmitImmediately() {
    if (this._tempText) {
      this._write(this._tempText);
      this._tempText = "";
      this._submitCount++;
    }
  }
  _batchSubmit(text) {
    this._tempText += text;
    if (this._isFirstSubmit) {
      this._isFirstSubmit = false;
      setTimeout(() => {
        if (this._submitCount === 0) {
          this._batchSubmitImmediately();
        }
      }, this.config.firstReplyTimeout);
    } else if (this._submitCount === 0) {
      if (this._tempText.length > this.config.maxReplyLength) {
        this._batchSubmitImmediately();
      }
    }
  }
  _write(text, options) {
    this._remainingText += text;
    while (this._remainingText.length > 0) {
      const lastCutIndex = (options == null ? void 0 : options.force) ? this.config.maxReplyLength : this._findLastCutIndex(this._remainingText);
      if (lastCutIndex > 0) {
        const currentChunk = this._remainingText.substring(0, lastCutIndex);
        this._chunks.push(currentChunk);
        this._remainingText = this._remainingText.substring(lastCutIndex);
      } else {
        break;
      }
    }
  }
  _findLastCutIndex(text) {
    let lastCutIndex = -1;
    for (let i = 0; i < Math.min(text.length, this.config.maxReplyLength); i++) {
      if (this.config.sentenceEndings.includes(text[i])) {
        lastCutIndex = i + 1;
      }
    }
    return lastCutIndex;
  }
};

exports.StreamResponse = StreamResponse;
