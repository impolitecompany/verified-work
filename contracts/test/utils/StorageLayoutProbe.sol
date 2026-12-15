// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";

/// @dev Not deployed and not used by any test. AgreementEvaluator keeps all state in an ERC-7201 namespaced
///      struct, which `forge inspect AgreementEvaluator storage-layout` does not show (it only lists
///      ordinary state variables, of which there must be none). Placing the struct at slot 0 of this probe
///      makes the compiler print the layout of EvaluatorStorage and JobData for tools/storage-layout.py.
contract StorageLayoutProbe {
    AgreementEvaluator.EvaluatorStorage internal evaluatorStorage;
}
