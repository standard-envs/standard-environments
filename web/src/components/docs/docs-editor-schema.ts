import { BlockNoteSchema, createCodeBlockSpec, createHeadingBlockSpec, defaultBlockSpecs } from "@blocknote/core";
import { EDITOR_CODE_LANGUAGES } from "@/lib/code-languages";
import { docsEditorImageSpec, docsEditorVideoSpec } from "./docs-editor-image";

/** Offer only block types that the documentation API validates and readers render. */
export const docsEditorSchema = BlockNoteSchema.create({ blockSpecs: {
  paragraph: defaultBlockSpecs.paragraph,
  heading: createHeadingBlockSpec({ levels: [1, 2, 3], allowToggleHeadings: false }),
  bulletListItem: defaultBlockSpecs.bulletListItem,
  numberedListItem: defaultBlockSpecs.numberedListItem,
  checkListItem: defaultBlockSpecs.checkListItem,
  quote: defaultBlockSpecs.quote,
  codeBlock: createCodeBlockSpec({ supportedLanguages: EDITOR_CODE_LANGUAGES }),
  image: docsEditorImageSpec,
  video: docsEditorVideoSpec,
  table: defaultBlockSpecs.table,
  divider: defaultBlockSpecs.divider,
} });
