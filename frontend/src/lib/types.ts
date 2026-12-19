export interface User {
  id: string;
  email: string;
  name: string;
  role: "user" | "admin";
  is_active: boolean;
  created_at: string;
}

export interface Citation {
  title: string;
  url: string;
  heading_path: string;
  score: number;
}

export interface MessageFeedback {
  rating: "up" | "down";
  comment: string;
}

export interface ChatMessageItem {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  citations: Citation[];
  tools_used: string[];
  abstained?: boolean;
  feedback?: MessageFeedback | null;
  created_at: string;
}

export interface ChatSession {
  id: string;
  user_id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface TokenUsage {
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  cost_inr: number;
}

export interface ChatStreamMetadata {
  type: "metadata";
  conversation_id: string;
  message_id: string;
  citations: Citation[];
  tools_used: string[];
  abstained: boolean;
}

export interface ChatStreamContent {
  type: "content";
  delta: string;
}

export interface ChatStreamError {
  type: "error";
  error: string;
}

export interface ChatStreamEnd {
  type: "end";
  conversation_id: string;
  message_id: string;
  usage: TokenUsage;
  latency_ms: number;
  errored: boolean;
}

export type ChatStreamEvent =
  | ChatStreamMetadata
  | ChatStreamContent
  | ChatStreamError
  | ChatStreamEnd;

export interface SourceItem {
  id: string;
  name: string;
  slug: string;
  type: "url" | "sitemap" | "text" | "pdf";
  url: string | null;
  crawl: boolean;
  status: "pending" | "processing" | "completed" | "error";
  document_count: number;
  last_synced_at: string | null;
  last_error: string | null;
  created_at: string;
}

export interface DocumentItem {
  id: string;
  source_id: string;
  url: string;
  title: string;
  status: "active" | "deleted";
  is_active: boolean;
  content_hash: string;
  chunk_count: number;
  updated_at: string | null;
}

export interface ChunkItem {
  point_id: string;
  chunk_index: number;
  heading_path: string;
  text: string;
  is_active: boolean;
  content_hash: string;
}

export interface ChatSettings {
  persona: string;
  system_instructions: string;
  top_k: number;
  similarity_threshold: number;
  fallback_message: string;
  updated_at?: string | null;
}

export interface WebhookParam {
  name: string;
  type: "str" | "int" | "float" | "bool";
  location: "query" | "path" | "body" | "header";
  required: boolean;
  description: string;
}

export interface WebhookItem {
  id: string;
  name: string;
  description: string;
  url: string;
  method: "GET" | "POST" | "PUT" | "PATCH";
  parameters: WebhookParam[];
  auth_type: "none" | "bearer" | "api_key";
  auth_header: string;
  has_auth_token: boolean;
  response_paths: string[];
  timeout_sec: number;
  is_active: boolean;
  created_at?: string | null;
}

export interface LeadItem {
  id: string;
  user_id: string | null;
  conversation_id: string | null;
  name: string;
  email: string;
  phone: string;
  notes: string;
  created_at: string;
}
