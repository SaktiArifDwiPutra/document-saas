"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

import {
  ApiClientError,
  fetchCurrentUser,
  logoutUser,
  refreshSession,
  type AuthTokenData,
  type UserProfile,
} from "@/lib/auth";
import {
  clearStoredActiveWorkspaceId,
  listWorkspaces,
  resolveActiveWorkspace,
  setStoredActiveWorkspaceId,
  type WorkspaceItem,
} from "@/lib/workspaces";

export type SessionStatus = "loading" | "authenticated" | "unauthenticated";

export interface AppSessionContextValue {
  status: SessionStatus;
  accessToken: string | null;
  csrfToken: string | null;
  user: UserProfile | null;
  workspaces: WorkspaceItem[];
  activeWorkspace: WorkspaceItem | null;
  errorMessage: string | null;
  hydrateSession: () => Promise<AuthTokenData | null>;
  adoptAuthSession: (authData: AuthTokenData) => Promise<void>;
  switchWorkspace: (workspaceId: string) => WorkspaceItem | null;
  refreshWorkspaces: (preferredWorkspaceId?: string) => Promise<WorkspaceItem[]>;
  refreshUser: () => Promise<UserProfile | null>;
  logout: () => Promise<void>;
}

const SessionContext = createContext<AppSessionContextValue | null>(null);

function useSessionState(enabled: boolean): AppSessionContextValue {
  const [status, setStatus] = useState<SessionStatus>(enabled ? "loading" : "unauthenticated");
  const [accessToken, setAccessToken] = useState<string | null>(null);
  const [csrfToken, setCsrfToken] = useState<string | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [workspaces, setWorkspaces] = useState<WorkspaceItem[]>([]);
  const [activeWorkspace, setActiveWorkspace] = useState<WorkspaceItem | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const applyWorkspaceSelection = useCallback(
    (items: WorkspaceItem[], preferredId?: string): WorkspaceItem | null => {
      const preferred =
        preferredId !== undefined ? items.find((item) => item.id === preferredId) ?? null : null;
      const selected = preferred ?? resolveActiveWorkspace(items);
      setWorkspaces(items);
      setActiveWorkspace(selected);
      if (selected) {
        setStoredActiveWorkspaceId(selected.id);
      } else {
        clearStoredActiveWorkspaceId();
      }
      return selected;
    },
    [],
  );

  const hydrateSession = useCallback(async (): Promise<AuthTokenData | null> => {
    setStatus("loading");
    setErrorMessage(null);
    try {
      const session = await refreshSession();
      const wsResult = await listWorkspaces(session.access_token, 1, 50);
      setAccessToken(session.access_token);
      setCsrfToken(session.csrf_token);
      setUser(session.user);
      applyWorkspaceSelection(wsResult.items);
      setStatus("authenticated");
      return session;
    } catch (err) {
      setAccessToken(null);
      setCsrfToken(null);
      setUser(null);
      setWorkspaces([]);
      setActiveWorkspace(null);
      setStatus("unauthenticated");
      if (err instanceof ApiClientError && err.code !== "UNAUTHENTICATED") {
        setErrorMessage(err.message);
      }
      return null;
    }
  }, [applyWorkspaceSelection]);

  const adoptAuthSession = useCallback(
    async (authData: AuthTokenData): Promise<void> => {
      setErrorMessage(null);
      setAccessToken(authData.access_token);
      setCsrfToken(authData.csrf_token);
      setUser(authData.user);
      try {
        const wsResult = await listWorkspaces(authData.access_token, 1, 50);
        applyWorkspaceSelection(wsResult.items);
      } catch (err) {
        if (err instanceof ApiClientError) {
          setErrorMessage(err.message);
        }
      }
      setStatus("authenticated");
    },
    [applyWorkspaceSelection],
  );

  const switchWorkspace = useCallback(
    (workspaceId: string): WorkspaceItem | null => {
      const found = workspaces.find((item) => item.id === workspaceId) ?? null;
      if (!found) {
        return null;
      }
      setActiveWorkspace(found);
      setStoredActiveWorkspaceId(found.id);
      return found;
    },
    [workspaces],
  );

  const refreshWorkspaces = useCallback(
    async (preferredWorkspaceId?: string): Promise<WorkspaceItem[]> => {
      if (!accessToken) {
        return [];
      }
      const wsResult = await listWorkspaces(accessToken, 1, 50);
      applyWorkspaceSelection(wsResult.items, preferredWorkspaceId);
      return wsResult.items;
    },
    [accessToken, applyWorkspaceSelection],
  );

  const refreshUser = useCallback(async (): Promise<UserProfile | null> => {
    if (!accessToken) {
      return null;
    }
    const profile = await fetchCurrentUser(accessToken);
    setUser(profile);
    return profile;
  }, [accessToken]);

  const logout = useCallback(async (): Promise<void> => {
    try {
      await logoutUser(csrfToken ?? undefined);
    } catch {
      // Tetap bersihkan state lokal agar user tidak terjebak di sesi lama.
    } finally {
      clearStoredActiveWorkspaceId();
      setAccessToken(null);
      setCsrfToken(null);
      setUser(null);
      setWorkspaces([]);
      setActiveWorkspace(null);
      setErrorMessage(null);
      setStatus("unauthenticated");
    }
  }, [csrfToken]);

  useEffect(() => {
    if (!enabled) {
      return;
    }
    let cancelled = false;
    (async () => {
      setStatus("loading");
      setErrorMessage(null);
      try {
        const session = await refreshSession();
        if (cancelled) return;
        const wsResult = await listWorkspaces(session.access_token, 1, 50);
        if (cancelled) return;
        setAccessToken(session.access_token);
        setCsrfToken(session.csrf_token);
        setUser(session.user);
        applyWorkspaceSelection(wsResult.items);
        setStatus("authenticated");
      } catch (err) {
        if (cancelled) return;
        setAccessToken(null);
        setCsrfToken(null);
        setUser(null);
        setWorkspaces([]);
        setActiveWorkspace(null);
        setStatus("unauthenticated");
        if (err instanceof ApiClientError && err.code !== "UNAUTHENTICATED") {
          setErrorMessage(err.message);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [enabled, applyWorkspaceSelection]);

  return useMemo(
    () => ({
      status,
      accessToken,
      csrfToken,
      user,
      workspaces,
      activeWorkspace,
      errorMessage,
      hydrateSession,
      adoptAuthSession,
      switchWorkspace,
      refreshWorkspaces,
      refreshUser,
      logout,
    }),
    [
      status,
      accessToken,
      csrfToken,
      user,
      workspaces,
      activeWorkspace,
      errorMessage,
      hydrateSession,
      adoptAuthSession,
      switchWorkspace,
      refreshWorkspaces,
      refreshUser,
      logout,
    ],
  );
}

export function SessionProvider({ children }: { children: ReactNode }) {
  const value = useSessionState(true);
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useAppSession(): AppSessionContextValue {
  const ctx = useContext(SessionContext);
  const standalone = useSessionState(ctx === null);
  return ctx ?? standalone;
}

