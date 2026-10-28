// What a contact submission can be about; the form renders these and the Worker accepts only these.

/** Request type values mapped to the label shown on the form and in the email subject. */
export const REQUEST_TYPES = {
  inquiry: "General inquiry",
  access: "Platform access request",
  workflow: "Workflow build request",
} as const satisfies Record<string, string>;

/** One of the request type values the form offers and the Worker accepts. */
export type RequestType = keyof typeof REQUEST_TYPES;

/** Whether a submitted value is one of the request types. */
export const isRequestType = (value: string): value is RequestType => Object.hasOwn(REQUEST_TYPES, value);
