"use client";

import { createContext, useContext } from "react";
import { createPortal } from "react-dom";

import { Failure } from "@/components/workflow-refinement";

/** Only a folded card supplies an alert container. */
export const LoopSettingsAlerts = createContext<HTMLElement | null>(null);

/** Keep a field's error and its read retry together when the disclosure hides the field. */
export function SettingFailure({ field, text, onRetry }: { field?: string; text: string; onRetry?: () => void }) {
  const outlet = useContext(LoopSettingsAlerts);
  const message = outlet && field ? `${field}: ${text}` : text;
  const alert = <Failure text={message} onRetry={onRetry} />;
  return outlet ? createPortal(alert, outlet) : alert;
}
