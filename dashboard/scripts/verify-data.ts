import { verifyPublicData } from "../lib/data";
import { loadResearchIndex } from "../lib/research-data";

const index = verifyPublicData();
console.log(`Verified ${index.samples.length} reviewer samples and ${index.pairs.length} matched triplets for ${index.release_id}.`);
const research = loadResearchIndex();
if (research) console.log(`Verified ${research.datasets.length} research dataset entries and ${research.procedural_profiles.length} difficulty profiles.`);
