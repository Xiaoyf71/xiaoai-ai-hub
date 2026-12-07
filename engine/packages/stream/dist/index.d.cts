import { StreamResponseConfig } from './config.cjs';

type ResponseStatus = 'idle' | 'responding' | 'finished' | 'canceled';
declare class StreamResponse {
    /**
     * 将已有的文字回复转换成分句回复
     */
    static chunk(text: string, config?: StreamResponseConfig): StreamResponse | undefined;
    status: ResponseStatus;
    config: StreamResponseConfig;
    private static _globalConfig;
    static init(config?: StreamResponseConfig): void;
    constructor(config?: StreamResponseConfig);
    /**
     * 写入流式响应
     */
    write(_text: string): void;
    /**
     * 读取下一个句子分片
     */
    read(): {
        next?: string;
        noMore: boolean;
    };
    /**
     * 结束流式响应，返回最终结果
     */
    flush(): string | null;
    /**
     * 获取最终结果
     *
     * 如果流式响应未结束，会一直等待直到结束
     */
    result(): Promise<string | null>;
    /**
     * 取消流式响应
     *
     * 如果流式响应未结束，会直接返回最终结果
     */
    cancel(): string;
    private _chunks;
    private _isFirstSubmit;
    private _result;
    private _tempText;
    private _remainingText;
    private _nextIdx;
    private _forceChunkText;
    private _submitCount;
    private _batchSubmitImmediately;
    private _batchSubmit;
    private _write;
    private _findLastCutIndex;
}

export { StreamResponse };
