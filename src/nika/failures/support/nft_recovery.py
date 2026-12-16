"""Remove only the nftables rules added by a fault instance."""

import json

from nika.service.lab.nft_api import NFT_PATH, nft_chain_has_rule, nft_drop_chains


class NftDropRecovery:
    def __init__(self):
        self.rules = []
        self.tracking_complete = True

    @staticmethod
    def _handles(runtime, node, family):
        raw = runtime.exec(
            node,
            NFT_PATH
            + "if command -v nft >/dev/null; then nft -j list ruleset; else echo '{\"nftables\":[]}'; fi",
        )
        entries = json.loads(raw)["nftables"]
        return {
            (rule["chain"], int(rule["handle"])): rule
            for entry in entries
            if (rule := entry.get("rule"))
            and rule.get("family") == family
            and rule.get("table") == "filter"
        }

    def add(self, runtime, node, rule, *, family="inet"):
        before = self._handles(runtime, node, family)
        try:
            runtime.add_nft_drop_rule(node, rule, family=family)
        finally:
            try:
                after = self._handles(runtime, node, family)
                added = after.keys() - before.keys()
                for chain in nft_drop_chains(family):
                    candidates = [h for c, h in added if c == chain]
                    if not candidates:
                        continue
                    # Use nft's canonical spelling, just as failure verification does.
                    # A handle alone cannot disambiguate concurrent insertions.
                    if len(candidates) > 1 or "expr" in after[chain, candidates[0]]:
                        listing = runtime.exec(
                            node,
                            NFT_PATH + f"nft -a list chain {family} filter {chain}",
                        )
                        matches = {
                            int(handle)
                            for line in listing.splitlines()
                            for text, marker, handle in [line.rpartition("# handle ")]
                            if marker and nft_chain_has_rule(text, rule)
                        }
                        candidates = [h for h in candidates if h in matches]
                    if len(candidates) != 1:
                        self.tracking_complete = False
                        continue
                    self.rules.append((node, family, after[chain, candidates[0]]))
            except Exception:
                self.tracking_complete = False
                raise

    def restore(self, runtime):
        for node, family, original in reversed(self.rules):
            chain, handle = original["chain"], int(original["handle"])
            current = self._handles(runtime, node, family).get((chain, handle))
            if current == original:
                runtime.exec(
                    node,
                    NFT_PATH
                    + f"nft delete rule {family} filter {chain} handle {handle}",
                )
            elif current is not None:
                self.tracking_complete = False
        return self.tracking_complete and all(
            (rule["chain"], int(rule["handle"]))
            not in self._handles(runtime, node, family)
            for node, family, rule in self.rules
        )
