import type {PublicationDocumentOptions, PublishedTable} from './publication.ts';

/** Private server-only column grants appended to `SERVER_READS` during a hosted build. */
export const EXTRA_SERVER_READS: readonly PublishedTable[] = [];

/** Deployment-specific publication name or database login overrides; empty in public core. */
export const PUBLICATION_OVERRIDES: Pick<PublicationDocumentOptions, 'publication' | 'zeroServerDbLogin'> = {};
