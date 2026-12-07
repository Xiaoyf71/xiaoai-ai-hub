'use strict';

var chunkXAEBZNG6_cjs = require('./chunk-XAEBZNG6.cjs');
var chunkEP4QBXRR_cjs = require('./chunk-EP4QBXRR.cjs');
var utils = require('@mi-gpt/utils');
var OpenAIClient = require('openai');
var proxyAgent = require('proxy-agent');

function _interopDefault (e) { return e && e.__esModule ? e : { default: e }; }

var OpenAIClient__default = /*#__PURE__*/_interopDefault(OpenAIClient);

var _OpenAI = class {
  _client;
  _abortCallbacks = {};
  config = {};
  init(config) {
    var _a;
    this.config = utils.deepMerge(chunkXAEBZNG6_cjs.kDefaultOpenAIConfig, config);
    this._client ??= new OpenAIClient__default.default({
      baseURL: this.config.baseURL,
      apiKey: this.config.apiKey,
      httpAgent: this.config.enableProxy ? new proxyAgent.ProxyAgent() : void 0,
      ...(_a = this.config.extra) == null ? void 0 : _a.clientOptions
    });
  }
  dispose() {
    this._client = null;
    this._abortCallbacks = {};
  }
  cancel(requestId) {
    if (requestId && this._abortCallbacks[requestId]) {
      this._abortCallbacks[requestId]();
      delete this._abortCallbacks[requestId];
    }
  }
  async chat(options) {
    var _a, _b, _c, _d, _e, _f, _g, _h, _i;
    const { requestId, onStream, requestOptions, createParams, onError } = options;
    let signal;
    if (requestId) {
      const controller = new AbortController();
      this._abortCallbacks[requestId] = () => controller.abort();
      signal = controller.signal;
    }
    const params = utils.deepMerge(
      {
        model: this.config.model,
        ...(_a = this.config.extra) == null ? void 0 : _a.createParams
      },
      createParams
    );
    const mergedRequestOptions = utils.deepMerge(
      {
        ...(_b = this.config.extra) == null ? void 0 : _b.requestOptions
      },
      { ...requestOptions, signal }
    );
    let fallbackNotice = "";
    const webSearchEnabled = !params.stream && ((_c = this.config.webSearch) == null ? void 0 : _c.enabled) && (this.config.webSearch.strategy === "auto" || chunkEP4QBXRR_cjs.shouldUseWebSearch(params.messages));
    if (webSearchEnabled) {
      try {
        const response = await this._client.responses.create(
          {
            model: params.model,
            input: params.messages,
            tools: [{ type: "web_search" }],
            tool_choice: "auto"
          },
          mergedRequestOptions
        );
        const result2 = chunkEP4QBXRR_cjs.parseWebSearchResponse(response);
        if (!result2.text) {
          throw new Error("Responses API \u672A\u8FD4\u56DE\u53EF\u64AD\u653E\u7684\u6587\u5B57");
        }
        if (result2.searched) {
          if (result2.sources.length > 0) {
            console.log(
              "\u{1F310} \u8054\u7F51\u6765\u6E90\uFF1A",
              result2.sources.map((source) => `${source.title}: ${source.url}`).join("\n")
            );
          } else {
            console.log("\u{1F310} \u5DF2\u4F7F\u7528\u8054\u7F51\u641C\u7D22");
          }
        }
        if (requestId) {
          delete this._abortCallbacks[requestId];
        }
        return result2.text;
      } catch (error) {
        if (signal == null ? void 0 : signal.aborted) {
          if (requestId) {
            delete this._abortCallbacks[requestId];
          }
          return "";
        }
        const message = error instanceof Error ? error.message : String(error);
        console.error(`\u274C \u8054\u7F51\u641C\u7D22\u5F02\u5E38\uFF0C\u5C06\u4F7F\u7528\u666E\u901A\u6A21\u578B\u56DE\u7B54\uFF1A${message}`);
        fallbackNotice = ((_d = this.config.webSearch) == null ? void 0 : _d.fallbackNotice) ?? "";
      }
    }
    const res = await this._client.chat.completions.create(
      params,
      mergedRequestOptions
    ).catch(async (e) => {
      const message = e instanceof Error ? e.message : String(e);
      console.error(`\u274C LLM \u54CD\u5E94\u5F02\u5E38\uFF1A${message}`);
      await (onError == null ? void 0 : onError(e));
      return null;
    });
    let result = "";
    if (params.stream) {
      for await (const chunk of res ?? []) {
        const text = ((_f = (_e = chunk.choices[0]) == null ? void 0 : _e.delta) == null ? void 0 : _f.content) || "";
        const aborted = requestId && !Object.keys(this._abortCallbacks).includes(requestId);
        if (aborted) {
          result = "";
          break;
        }
        if (text) {
          result += text;
          onStream == null ? void 0 : onStream(text);
        }
      }
    } else {
      result = ((_i = (_h = (_g = res == null ? void 0 : res.choices) == null ? void 0 : _g[0]) == null ? void 0 : _h.message) == null ? void 0 : _i.content) ?? "";
      if (fallbackNotice && result) {
        result = `${fallbackNotice}${result}`;
      }
    }
    if (requestId) {
      delete this._abortCallbacks[requestId];
    }
    return result;
  }
};
var OpenAI = new _OpenAI();

Object.defineProperty(exports, "parseWebSearchResponse", {
  enumerable: true,
  get: function () { return chunkEP4QBXRR_cjs.parseWebSearchResponse; }
});
Object.defineProperty(exports, "sanitizeWebSearchText", {
  enumerable: true,
  get: function () { return chunkEP4QBXRR_cjs.sanitizeWebSearchText; }
});
Object.defineProperty(exports, "shouldUseWebSearch", {
  enumerable: true,
  get: function () { return chunkEP4QBXRR_cjs.shouldUseWebSearch; }
});
exports.OpenAI = OpenAI;
