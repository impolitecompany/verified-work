// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {WorkSettlement} from "../../src/WorkSettlement.sol";
import {WorkSettlementV1} from "../fixtures/WorkSettlementV1.sol";

/// @dev WorkSettlement keeps its state in an ERC-7201 struct, which `forge inspect storageLayout` does
///      not show. These two contracts put the struct in slot 0 so that the member offsets can be read
///      and compared (tools/storage-layout-diff.sh). Never deployed.
contract LayoutProbe {
    WorkSettlement.SettlementStorage internal layout;
}

contract LayoutProbeV1 {
    WorkSettlementV1.SettlementStorage internal layout;
}
