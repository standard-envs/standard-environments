import { useMDXComponents as getDocsMDXComponents } from 'nextra-theme-docs'
import { Cast } from './components/cast'

const docsComponents = getDocsMDXComponents()

export const useMDXComponents = components => ({
  ...docsComponents,
  Cast,
  ...components
})
