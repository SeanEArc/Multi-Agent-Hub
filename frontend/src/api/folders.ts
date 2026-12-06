// The folder picker and git details of a project folder.
import { request } from "./client";

export interface GitInfo {
  is_repo: boolean;
  root: string | null;
  branch: string | null;
  has_commits: boolean;
  // Uncommitted changes in the user's checkout (`git status --short`).
  changes: string[];
}

export interface FolderEntry {
  name: string;
  path: string;
}

export interface FolderListing {
  // null at the top level (home folder and drives).
  path: string | null;
  parent: string | null;
  folders: FolderEntry[];
}

export const foldersApi = {
  listFolders: (path: string | null, showHidden = false) => {
    const params = new URLSearchParams();
    if (path) params.set("path", path);
    if (showHidden) params.set("show_hidden", "true");
    return request<FolderListing>(`/folders?${params}`);
  },
  gitInfo: (path: string) => request<GitInfo>(`/folders/git?${new URLSearchParams({ path })}`),
};
