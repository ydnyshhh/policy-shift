import { verifyPublicData } from "../lib/data";
import { loadResearchIndex } from "../lib/research-data";
import { loadProcedural, loadSupplement } from "../lib/procedural-data";
import { loadM17Projection } from "../lib/m17-data";

const index = verifyPublicData();
console.log(`Verified ${index.samples.length} reviewer samples and ${index.pairs.length} matched triplets for ${index.release_id}.`);
const research = loadResearchIndex();
if (research) console.log(`Verified ${research.datasets.length} research dataset entries and ${research.procedural_profiles.length} difficulty profiles.`);
const procedural = loadProcedural();
const m17 = loadM17Projection();
if (m17 && m17.dataset_sha256 !== procedural?.release.dataset_sha256) {
  throw new Error("M17 must bind the verified procedural dataset projection.");
}
if (procedural) console.log(`Verified ${procedural.release.samples.length} procedural samples and their reviewer downloads.`);
if (process.env.POLICYSHIFT_REQUIRE_RESEARCH === "1" && (!research?.studies || !procedural || !loadSupplement() ||
    research.datasets[1].manifest_sha256 !== procedural.release.dataset_sha256)) {
  throw new Error("The required paired research and procedural reviewer projections are missing or disagree.");
}
