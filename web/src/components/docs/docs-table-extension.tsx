/** Props passed to the optional extension rendered beneath a guide table. */
export type DocsTableExtensionProps = {
  slug: string;
  blockId: string;
};

/** Default empty extension slot for deployments without table add-ons. */
export function DocsTableExtension(props: DocsTableExtensionProps) {
  void props;
  return null;
}
