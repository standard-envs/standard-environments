import { Footer, Layout, Navbar } from 'nextra-theme-docs'
import { Head } from 'nextra/components'
import { getPageMap } from 'nextra/page-map'
import 'nextra-theme-docs/style.css'

export const metadata = {
  title: 'general-environments ramp-up',
  description: 'A ramp-up guide to the general-environments system'
}

const navbar = <Navbar logo={<b>general-environments ramp-up</b>} />
const footer = <Footer>Built from a read-only exploration; see each page for what was run and what was read.</Footer>

/** Wraps every page in the docs theme: navbar, sidebar built from content/, and footer. */
export default async function RootLayout({ children }) {
  return (
    <html lang="en" dir="ltr" suppressHydrationWarning>
      <Head />
      <body>
        <Layout navbar={navbar} pageMap={await getPageMap()} footer={footer} search={null} editLink={null} feedback={{ content: null }}>
          {children}
        </Layout>
      </body>
    </html>
  )
}
