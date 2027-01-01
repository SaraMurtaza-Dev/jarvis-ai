"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { JarvisApiError } from "@/lib/api-client";
import type { UiDataStatus } from "@/lib/types";

export interface UsePollingOptions<T> {
  readonly intervalMs: number;
  readonly enabled?: boolean;
  readonly isEmpty?: (data: T) => boolean;
  readonly stopWhen?: (data: T) => boolean;
  readonly maxBackoffMs?: number;
}

export interface UsePollingState<T> {
  readonly status: UiDataStatus;
  readonly data: T | null;
  readonly error: JarvisApiError | null;
  readonly lastUpdatedAt: Date | null;
  readonly isRefreshing: boolean;
  readonly refresh: () => void;
}

/**
 * Abort-safe polling hook implementing all 6 frozen UI states:
 * loading, empty, success, offline, error, and stale.
 *
 * - Aborts in-flight requests on unmount or refresh.
 * - Pauses when document.visibilityState === "hidden".
 * - Backs off on failures (2s -> 4s -> maxBackoffMs) and resets immediately on recovery.
 * - Stops polling immediately when `stopWhen(data)` returns true.
 */
export function usePolling<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  options: UsePollingOptions<T>
): UsePollingState<T> {
  const {
    intervalMs,
    enabled = true,
    isEmpty,
    stopWhen,
    maxBackoffMs = 5000,
  } = options;

  const [status, setStatus] = useState<UiDataStatus>("loading");
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<JarvisApiError | null>(null);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<Date | null>(null);
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);

  const fetcherRef = useRef(fetcher);
  const isEmptyRef = useRef(isEmpty);
  const stopWhenRef = useRef(stopWhen);
  const dataRef = useRef<T | null>(null);
  const failureCountRef = useRef(0);
  const stoppedRef = useRef(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const controllerRef = useRef<AbortController | null>(null);

  fetcherRef.current = fetcher;
  isEmptyRef.current = isEmpty;
  stopWhenRef.current = stopWhen;

  const clearScheduled = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const execute = useCallback(async () => {
    if (!enabled) return;

    clearScheduled();
    if (controllerRef.current) {
      controllerRef.current.abort();
    }
    const controller = new AbortController();
    controllerRef.current = controller;
    setIsRefreshing(true);

    try {
      const next = await fetcherRef.current(controller.signal);
      if (controller.signal.aborted) return;

      failureCountRef.current = 0;
      dataRef.current = next;
      setData(next);
      setError(null);
      setLastUpdatedAt(new Date());

      const empty = isEmptyRef.current ? isEmptyRef.current(next) : false;
      setStatus(empty ? "empty" : "success");

      if (stopWhenRef.current && stopWhenRef.current(next)) {
        stoppedRef.current = true;
        return;
      }

      if (intervalMs > 0 && document.visibilityState !== "hidden") {
        timerRef.current = setTimeout(() => {
          void execute();
        }, intervalMs);
      }
    } catch (err) {
      if (controller.signal.aborted) return;
      if (err instanceof DOMException && err.name === "AbortError") return;

      const apiErr =
        err instanceof JarvisApiError
          ? err
          : new JarvisApiError({
              status: 0,
              errorCode: "UNEXPECTED_ERROR",
              message: err instanceof Error ? err.message : "Unexpected client error.",
              isOffline: false,
            });

      failureCountRef.current += 1;
      setError(apiErr);

      if (dataRef.current !== null) {
        setStatus("stale");
      } else {
        setStatus(apiErr.isOffline ? "offline" : "error");
      }

      if (intervalMs > 0 && document.visibilityState !== "hidden") {
        const backoff = Math.min(
          maxBackoffMs,
          Math.max(intervalMs, 2000 * 2 ** (failureCountRef.current - 1))
        );
        timerRef.current = setTimeout(() => {
          void execute();
        }, backoff);
      }
    } finally {
      if (!controller.signal.aborted) {
        setIsRefreshing(false);
      }
    }
  }, [clearScheduled, enabled, intervalMs, maxBackoffMs]);

  const refresh = useCallback(() => {
    stoppedRef.current = false;
    void execute();
  }, [execute]);

  useEffect(() => {
    stoppedRef.current = false;
    failureCountRef.current = 0;

    if (!enabled) {
      clearScheduled();
      return;
    }

    void execute();

    const handleVisibility = () => {
      if (document.visibilityState === "hidden") {
        clearScheduled();
      } else if (!stoppedRef.current && enabled) {
        void execute();
      }
    };

    document.addEventListener("visibilitychange", handleVisibility);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibility);
      clearScheduled();
      if (controllerRef.current) {
        controllerRef.current.abort();
        controllerRef.current = null;
      }
    };
  }, [clearScheduled, enabled, execute]);

  return {
    status,
    data,
    error,
    lastUpdatedAt,
    isRefreshing,
    refresh,
  };
}
