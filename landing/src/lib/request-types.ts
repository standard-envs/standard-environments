// What a contact submission can be about; the form renders these and the Worker accepts only these.

/** Request type values mapped to the label shown on the form and in the email subject. */
export const REQUEST_TYPES: Record<string, string> = {
  inquiry: "General inquiry",
  access: "Platform access request",
  workflow: "Workflow build request",
};
