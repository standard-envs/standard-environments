"use client";

import { createContext, useContext } from "react";

export interface TranscriptReadState {
  readonly isPending: boolean;
  readonly error: Error | null;
  readonly hasMore: boolean;
  readonly isFetching: boolean;
  readonly loadedSteps: number;
  readonly totalSteps: number | null;
  readonly loadMore: () => void;
  readonly retry: () => void;
}

export const TranscriptReadContext = createContext<TranscriptReadState | undefined>(undefined);

/** Let viewer chrome consume host-owned pagination independently from the transcript data contract. */
export function useTranscriptReadState() {
  return useContext(TranscriptReadContext);
}
