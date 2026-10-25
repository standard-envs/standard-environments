import {writeFileSync} from 'node:fs';
import {publicationDocument} from './publication.ts';

// Regenerate the committed publication list after editing the client schema.
writeFileSync(new URL('../publication.json', import.meta.url), JSON.stringify(publicationDocument(), null, 2) + '\n');
