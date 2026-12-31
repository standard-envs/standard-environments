/** Look up a local function or initializer in the scope that owns this reference. */
function definition(context, id) {
  for (let scope = context.sourceCode.getScope(id); scope; scope = scope.upper) {
    const variable = scope.set.get(id.name);
    if (!variable) continue;
    const def = variable.defs[0];
    if (def?.type === "FunctionName") return def.node;
    if (def?.type === "Variable") return def.node.init;
    break;
  }
}

/** Collect class tokens from strings, templates and class helper arguments. */
function classes(context, element) {
  const attr = element.openingElement.attributes.find(
    (item) => item.type === "JSXAttribute" && item.name.name === "className",
  );
  const tokens = new Set();
  const visited = new Set();

  /** Follow each expression once, including references to shared class constants. */
  function collect(node) {
    if (!node || visited.has(node)) return;
    visited.add(node);
    switch (node.type) {
      case "Literal":
      case "TemplateElement": {
        const text = node.type === "Literal" ? node.value : node.value.raw;
        if (typeof text === "string") for (const token of text.split(/\s+/)) tokens.add(token);
        break;
      }
      case "TemplateLiteral":
        node.quasis.forEach(collect);
        node.expressions.forEach(collect);
        break;
      case "JSXExpressionContainer":
      case "TSAsExpression":
        collect(node.expression);
        break;
      case "ConditionalExpression":
        collect(node.consequent);
        collect(node.alternate);
        break;
      case "LogicalExpression":
        collect(node.left);
        collect(node.right);
        break;
      case "CallExpression":
        node.arguments.forEach(collect);
        break;
      case "ArrayExpression":
        node.elements.forEach(collect);
        break;
      case "SpreadElement":
        collect(node.argument);
        break;
      case "ObjectExpression":
        for (const property of node.properties) {
          if (property.type === "SpreadElement") collect(property);
          else if (property.value.type !== "Literal" || property.value.value) {
            if (!property.computed && property.key.type === "Identifier") tokens.add(property.key.name);
            else collect(property.key);
          }
        }
        break;
      case "Identifier":
        collect(definition(context, node));
        break;
    }
  }

  collect(attr?.value);
  return tokens;
}

/** Distinguish a card surface from divided rows and ordinary bordered controls. */
function isCard(context, element) {
  const tokens = classes(context, element);
  if (tokens.has("divide-y")) return false;
  if (tokens.has("surface-card")) return true;
  return element.openingElement.name.name !== "button" && tokens.has("border") &&
    ["rounded-lg", "rounded-xl", "rounded-2xl"].some((token) => tokens.has(token)) &&
    [...tokens].some((token) => /^bg-(panel|surface)(\/|$)/.test(token));
}

/** Find cards returned by a list callback, following local render helpers and components. */
function inspectMap(context, callback, candidates) {
  const visited = new Set();

  /** Follow wrappers down to the card, leaving dialogs and popovers out of the row layout. */
  function inspect(element) {
    const { name: tag, attributes } = element.openingElement;
    if (tag.type !== "JSXIdentifier" || ["tr", "td", "option", "dialog", "pre"].includes(tag.name)) return;
    if (attributes.some((attr) =>
      attr.name?.name === "popover" || (attr.name?.name === "role" && attr.value?.value === "dialog")
    )) return;
    if (/^[A-Z]/.test(tag.name) && tag.name !== "Link") {
      // Imported renderers have no local body. The shared Tile applies its own width limit.
      visit(definition(context, tag));
    } else if (isCard(context, element)) {
      candidates.add(element);
    } else {
      element.children.forEach(visit);
    }
  }

  /** Follow return paths once, stopping at nested functions unless the result calls them. */
  function visit(node) {
    if (!node || visited.has(node)) return;
    visited.add(node);
    switch (node.type) {
      case "Identifier": visit(definition(context, node)); break;
      case "ArrowFunctionExpression":
      case "FunctionExpression":
      case "FunctionDeclaration": visit(node.body); break;
      case "BlockStatement":
        for (const statement of node.body) {
          if (statement.type !== "FunctionDeclaration") visit(statement);
        }
        break;
      case "ReturnStatement": visit(node.argument); break;
      case "ConditionalExpression":
      case "IfStatement":
        visit(node.consequent);
        visit(node.alternate);
        break;
      case "SwitchStatement": node.cases.forEach(visit); break;
      case "SwitchCase": node.consequent.forEach(visit); break;
      case "TryStatement":
        visit(node.block);
        visit(node.handler?.body);
        visit(node.finalizer);
        break;
      case "LogicalExpression": visit(node.right); break;
      case "CallExpression":
        if (node.callee.type === "Identifier") visit(node.callee);
        break;
      case "ArrayExpression": node.elements.forEach(visit); break;
      case "JSXExpressionContainer":
      case "TSAsExpression":
      case "TSNonNullExpression": visit(node.expression); break;
      case "JSXFragment": node.children.forEach(visit); break;
      case "JSXElement": inspect(node); break;
    }
  }

  visit(callback);
}

const tileCard = {
  meta: {
    type: "problem",
    schema: [],
    messages: {
      tile: "A repeated card is a tile: use Tile inside TileGrid (DESIGN.md, Layout). A full-width row list takes a disable with its reason.",
    },
  },

  /** Defer reporting until nested table elements have identified their enclosing panels. */
  create(context) {
    const candidates = new Set();
    const tablePanels = new Set();
    return {
      /** Check inline callbacks and named renderers. */
      CallExpression(node) {
        if (["map", "flatMap"].includes(node.callee.property?.name)) {
          inspectMap(context, node.arguments[0], candidates);
        }
      },
      /** Articles and list items also catch cards rendered in a different file. */
      JSXElement(node) {
        const tag = node.openingElement.name.name;
        if (tag === "table") {
          for (const ancestor of context.sourceCode.getAncestors(node)) tablePanels.add(ancestor);
        }
        if (tag === "article" || tag === "li" || node.parent.openingElement?.name.name === "li") {
          if (isCard(context, node)) candidates.add(node);
        }
      },
      /** Report once even when a mapped card is also an article. */
      "Program:exit"() {
        for (const element of candidates) {
          if (!tablePanels.has(element)) context.report({ node: element.openingElement, messageId: "tile" });
        }
      },
    };
  },
};

export default tileCard;
