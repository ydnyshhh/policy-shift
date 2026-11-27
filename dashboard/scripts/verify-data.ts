import { verifyPublicData } from "../lib/data";

const index = verifyPublicData();
console.log(`Verified ${index.samples.length} reviewer samples and ${index.pairs.length} matched triplets for ${index.release_id}.`);
