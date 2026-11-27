import { verifyData } from "../lib/data";

const index = verifyData();
console.log(`Verified ${index.samples.length} reviewer samples for ${index.release_id}.`);
