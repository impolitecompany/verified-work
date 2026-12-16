// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {WorkSettlement} from "../../src/WorkSettlement.sol";
import {WorkSettlementV1} from "../fixtures/WorkSettlementV1.sol";
import {WorkSettlementV2} from "../fixtures/WorkSettlementV2.sol";
import {WorkSettlementV3} from "../fixtures/WorkSettlementV3.sol";

/// @dev WorkSettlement keeps its state in an ERC-7201 struct, which `forge inspect storageLayout` does
///      not show. These contracts put the struct in slot 0 so that the member offsets can be read
///      and compared (tools/storage-layout-diff.sh). Never deployed.
contract LayoutProbe {
    WorkSettlement.SettlementStorage internal layout;
}

contract LayoutProbeV1 {
    WorkSettlementV1.SettlementStorage internal layout;
}

contract LayoutProbeV2 {
    WorkSettlementV2.SettlementStorage internal layout;
}

contract LayoutProbeV3 {
    WorkSettlementV3.SettlementStorage internal layout;
}
