import { IMessage } from '@mi-gpt/chat';

interface ConversationRecord {
    answers: Array<{
        type: string;
        tts?: {
            text?: string;
        };
        llm?: {
            text?: string;
        };
    }>;
    query: string;
    requestId?: string;
    time: number;
}
interface MiMessageManagerOptions {
    getConversations?: (options?: {
        limit?: number;
        timestamp?: number;
    }) => Promise<{
        records: ConversationRecord[];
    } | undefined> | undefined;
    sleep?: (milliseconds: number) => Promise<void>;
    pendingPollInterval?: number;
    pendingPollTimeout?: number;
}
declare class MiMessageManager {
    private _lastQueryMsg?;
    private _tempQueryMsgs;
    private readonly _getConversations;
    private readonly _sleep;
    private readonly _pendingPollInterval;
    private readonly _pendingPollTimeout;
    constructor(options?: MiMessageManagerOptions);
    fetchNextMessage(): Promise<IMessage | undefined>;
    private _fetchFirstMessage;
    private _fetchNextMessage;
    /**
     * 拉取最新的 2 条消息，用于和上一条消息比对是否连续
     */
    private _fetchNext2Messages;
    private _hasNativeAnswer;
    private _waitForNativeAnswer;
    /**
     * 继续向上拉取其他新消息
     */
    private _fetchNextRemainingMessages;
    /**
     * 读取暂存的消息
     */
    private _fetchNextTempMessage;
    private _fetchHistoryMsgs;
}
declare const MiMessage: MiMessageManager;

export { MiMessage, MiMessageManager };
