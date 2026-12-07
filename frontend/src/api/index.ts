// Types and calls for the FastAPI backend, one file per area; `api` is every call in one object.
import { filesApi } from "./files";
import { foldersApi } from "./folders";
import { modelsApi } from "./models";
import { sessionsApi } from "./sessions";
import { settingsApi } from "./settings";
import { skillsApi } from "./skills";

export * from "./agents";
export { ApiError } from "./client";
export * from "./files";
export * from "./folders";
export * from "./models";
export * from "./sessions";
export * from "./settings";
export * from "./skills";

export const api = {
  ...sessionsApi,
  ...filesApi,
  ...modelsApi,
  ...settingsApi,
  ...foldersApi,
  ...skillsApi,
};
