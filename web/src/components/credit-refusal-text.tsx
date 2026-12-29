"use client";

import Link from "next/link";
import { Fragment } from "react";

import {
  creditRefusalHref,
  isUsageSettingsInstalled,
  splitCreditRefusalLine,
} from "@/lib/credit-refusal";

/** Render refusal text, linking Settings → Usage to balance top-up only when Usage is installed. */
export function CreditRefusalText({
  text,
  organizationId,
}: {
  text: string;
  organizationId?: string | null;
}) {
  if (!isUsageSettingsInstalled()) return <>{text}</>;
  const href = creditRefusalHref(organizationId);
  const lines = text.split("\n");
  return (
    <>
      {lines.map((line, lineIndex) => {
        const parts = splitCreditRefusalLine(line);
        return (
          <Fragment key={lineIndex}>
            {lineIndex > 0 ? "\n" : null}
            {parts.map((part, partIndex) =>
              part.isUsageLink ? (
                <Link
                  key={partIndex}
                  href={href}
                  className="text-accent underline underline-offset-2"
                >
                  {part.text}
                </Link>
              ) : (
                <Fragment key={partIndex}>{part.text}</Fragment>
              ),
            )}
          </Fragment>
        );
      })}
    </>
  );
}
