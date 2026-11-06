import { BlockNoteSchema, createHeadingBlockSpec, defaultBlockSpecs } from "@blocknote/core";
import { docsEditorImageSpec } from "./docs-editor-image";

/** Offer only block types that the documentation API validates and readers render. */
export const docsEditorSchema = BlockNoteSchema.create({ blockSpecs: {
  paragraph: defaultBlockSpecs.paragraph,
  heading: createHeadingBlockSpec({ levels: [1, 2, 3], allowToggleHeadings: false }),
  bulletListItem: defaultBlockSpecs.bulletListItem,
  numberedListItem: defaultBlockSpecs.numberedListItem,
  checkListItem: defaultBlockSpecs.checkListItem,
  quote: defaultBlockSpecs.quote,
  codeBlock: defaultBlockSpecs.codeBlock,
  image: docsEditorImageSpec,
  table: defaultBlockSpecs.table,
  divider: defaultBlockSpecs.divider,
} });
