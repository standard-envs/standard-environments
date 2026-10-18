import { useMDXComponents as getDocsMDXComponents } from 'nextra-theme-docs'
import { Cast } from './components/cast'

const docsComponents = getDocsMDXComponents()

/** Returns the docs theme's MDX components plus Cast; a page's own components win. */
export const useMDXComponents = components => ({
  ...docsComponents,
  Cast,
  ...components
})
