// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {IReputationSink} from "../../src/IReputationSink.sol";

/// @dev Deploys AgreementEvaluator the way it is meant to be deployed: a fresh implementation behind an
///      ERC1967Proxy, initialised in the proxy constructor. Every test and harness goes through this.
library EvaluatorDeployer {
    function deploy(
        ERC8183 escrow,
        IERC20 token,
        IReputationSink sink,
        address owner,
        address treasury,
        uint16 feeBps,
        uint256 trustedWindow,
        uint256 settleWindow
    ) internal returns (AgreementEvaluator) {
        AgreementEvaluator impl = new AgreementEvaluator();
        bytes memory init = abi.encodeCall(
            AgreementEvaluator.initialize, (escrow, token, sink, owner, treasury, feeBps, trustedWindow, settleWindow)
        );
        return AgreementEvaluator(address(new ERC1967Proxy(address(impl), init)));
    }
}
