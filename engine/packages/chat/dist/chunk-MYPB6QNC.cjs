'use strict';

// src/config.ts
var kDefaultChatConfig = {
  prompt: {
    system: "",
    user: "{msg}",
    assistant: "{msg}"
  },
  context: {
    vars: {},
    historyMaxLength: 10
  }
};

exports.kDefaultChatConfig = kDefaultChatConfig;
