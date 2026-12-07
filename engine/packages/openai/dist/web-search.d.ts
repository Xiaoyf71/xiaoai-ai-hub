interface WebSearchSource {
    title: string;
    url: string;
}
interface WebSearchResult {
    text: string;
    searched: boolean;
    sources: WebSearchSource[];
}
/**
 * Decide locally whether the latest user question needs fresh external information.
 */
declare function shouldUseWebSearch(messages: any[]): boolean;
/**
 * Remove links and provider citation markers that should not be read aloud by TTS.
 */
declare function sanitizeWebSearchText(text: string): string;
/**
 * Normalize the Responses API payload into text suitable for speech plus log-only sources.
 */
declare function parseWebSearchResponse(response: any): WebSearchResult;

export { type WebSearchResult, type WebSearchSource, parseWebSearchResponse, sanitizeWebSearchText, shouldUseWebSearch };
