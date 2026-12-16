export interface ProjectInfo { id: string; name: string }
export interface CurrentUser {
  user_id?: string;
  display_name?: string;
  email?: string | null;
  projects?: ProjectInfo[];
  current_project?: ProjectInfo | null;
}
export interface LoginOptions {
  landing?: string;
  failure?: string;
  namespace?: string;
  frameHeader?: string;
  apiPath?: string;
}
export interface FrameStart { url: string; proof: string }
export interface FrameResult { route: string; sessionKey: string }
export interface FrameProof { proof: string; ticket: string }
export interface FramePost {
  (path: "/frame/start", body: Record<string, never>): Promise<FrameStart>;
  (path: "/frame/finish", body: FrameProof): Promise<FrameResult>;
}
export interface BrowserSDK {
  init(options?: {
    onProjectChanged?: (project: ProjectInfo | null) => void;
    onExpired?: () => void;
    onError?: (error: unknown) => void;
  }): Promise<CurrentUser | null>;
  prepare(options?: {
    post?: FramePost;
    navigate?: (path: string) => Promise<void>;
    replace?: (path: string) => void;
  }): Promise<boolean>;
  headers(path: string | URL): Record<string, string>;
  fetch(path: string | URL, options?: RequestInit): Promise<Response>;
  watchProjects<T>(options: {
    origin: string;
    load: (signal: AbortSignal) => Promise<T>;
    changed: (result: T) => void;
    expired: () => void;
    failed?: (error: unknown) => void;
  }): () => void;
  clear(): void;
  logout(): Promise<void>;
}
export function createWorkbenchSDK(options?: LoginOptions): BrowserSDK;
export const WorkbenchSDK: BrowserSDK;
