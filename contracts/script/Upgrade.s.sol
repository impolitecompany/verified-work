// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Script} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {stdJson} from "forge-std/StdJson.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";

/**
 * @title Upgrade
 * @dev Deploys a new WorkSettlement implementation and points the proxy recorded in
 *      deployments/<chainId>.json at it with
 *      `upgradeToAndCall(implementation, initializeTotals(tokens))`, where `tokens` is the file's list.
 *      This is the script for the upgrade FROM the version in test/fixtures/WorkSettlementV3.sol (the
 *      three-rung ladder, domain version 2) TO the source in this repository (flat fee, deposit caps,
 *      domain version 3). `initializeTotals` runs once per proxy, so this script cannot be reused
 *      unchanged for a later upgrade.
 *
 *      Chains: 31337 and 42431 (Tempo testnet) only. The sender must be the proxy's owner; this and the
 *      state of the file are checked before anything is sent:
 *        - the file's `settlement` has code and its ERC-1967 implementation slot equals the file's
 *          `implementation` (a stale file is refused);
 *        - the sender is `owner()`.
 *      After the upgrade the script checks that the slot holds the new implementation, that owner,
 *      pending owner, treasury, fee, trusted window and pause flag are what they were, that the
 *      EIP-712 domain separator is the one of this source (name "WorkSettlement", version "3"), that
 *      the flat fee and both caps are zero, and that `totalCredit` of every listed token equals the
 *      proxy's balance of it.
 *
 *      OPERATOR PRE-FLIGHT, not checkable on-chain.
 *        1. Open jobs. The JobAuthorization type and the domain version change, so every signature made
 *           before the upgrade is void after it: a job that is open at the upgrade can never be
 *           settled, and evidence posted for it is dead. Stop the relayer from accepting new jobs and
 *           wait until every accepted job is settled or past its `expiry` (the contract keeps no list
 *           of open jobs; the relayer's own records are the only source).
 *        2. Tokens. The `tokens` list of the deployment file must contain every token in which anybody
 *           holds credit (every token that was ever allowlisted). The new version keeps a running
 *           total of credits per token and `withdraw` subtracts from it; for a token that is left out
 *           the total starts at zero and withdrawals of it revert until an upgrade repairs it.
 *        3. Run tools/storage-layout-diff.sh (the layout is not checked here).
 *      After it: switch every signer to the new types and domain version (`vectors.json`); set
 *      `setFlatFee` and `setCaps` when wanted (all three values start at zero: no flat fee, no caps).
 *      Credits, locks, used nonces, allowlists and configuration are untouched by the upgrade.
 *
 *      Simulation (nothing is sent, the file is not touched):
 *        forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --sender <owner address>
 *      Upgrade, by the owner:
 *        forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <name> --broadcast --gas-estimate-multiplier 110
 *      With `--broadcast` the file is rewritten: `implementation` is the new one and
 *      `previousImplementation` the one it replaced; every other field is kept.
 */
contract Upgrade is Script {
    using stdJson for string;

    uint256 internal constant TEMPO_TESTNET = 42431;
    bytes32 internal constant IMPLEMENTATION_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;

    struct Result {
        address settlement;
        address previousImplementation;
        address implementation;
    }

    struct Snapshot {
        address owner;
        address pendingOwner;
        address treasury;
        uint256 feeBps;
        uint256 trustedWindow;
        bool paused;
    }

    error ChainNotAllowed(uint256 chainId);
    error NoCodeAtProxy(address proxy);
    error StaleDeploymentFile(address recorded, address onChain);
    error NotOwner(address sender, address owner);
    error UpgradeDidNotTakeEffect();
    error StateChanged();
    error UnexpectedDomainSeparator();
    error UnexpectedFeeOrCaps();
    error TotalNotInitialized(address token, uint256 total, uint256 balance);

    function run() external returns (Result memory r) {
        _requireAllowedChain();
        string memory path = deploymentPath(block.chainid);
        string memory json = vm.readFile(path);
        address proxy = json.readAddress(".settlement");
        address recorded = json.readAddress(".implementation");
        _precheck(proxy, recorded, msg.sender);
        address[] memory tokens = json.readAddressArray(".tokens");
        vm.startBroadcast();
        r = _upgrade(proxy, tokens);
        vm.stopBroadcast();
        if (vm.isContext(VmSafe.ForgeContext.ScriptBroadcast)) write(path, json, r);
    }

    /// @dev The same upgrade pranked as `sender`, without broadcasting or touching a file, for
    ///      test/UpgradeScript.t.sol.
    function simulate(address proxy, address recordedImplementation, address sender, address[] memory tokens)
        external
        returns (Result memory r)
    {
        _requireAllowedChain();
        _precheck(proxy, recordedImplementation, sender);
        vm.startPrank(sender);
        r = _upgrade(proxy, tokens);
        vm.stopPrank();
    }

    function deploymentPath(uint256 chainId) public pure returns (string memory) {
        return string.concat("deployments/", vm.toString(chainId), ".json");
    }

    /// @dev Rewrites the deployment file from `json` (its previous content) with the new implementation.
    function write(string memory path, string memory json, Result memory r) public {
        string memory k = "upgrade";
        vm.serializeUint(k, "chainId", json.readUint(".chainId"));
        vm.serializeBool(k, "broadcast", json.readBool(".broadcast"));
        vm.serializeAddress(k, "deployer", json.readAddress(".deployer"));
        vm.serializeAddress(k, "owner", json.readAddress(".owner"));
        vm.serializeAddress(k, "treasury", json.readAddress(".treasury"));
        vm.serializeUint(k, "feeBps", json.readUint(".feeBps"));
        vm.serializeUint(k, "trustedWindow", json.readUint(".trustedWindow"));
        vm.serializeAddress(k, "tokens", json.readAddressArray(".tokens"));
        vm.serializeAddress(k, "settlement", r.settlement);
        vm.serializeAddress(k, "previousImplementation", r.previousImplementation);
        vm.writeJson(vm.serializeAddress(k, "implementation", r.implementation), path);
    }

    /// @dev The EIP-712 domain separator of the implementation in this repository, at `proxy`.
    function expectedDomainSeparator(address proxy) public view returns (bytes32) {
        return keccak256(
            abi.encode(
                keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"),
                keccak256("WorkSettlement"),
                keccak256("3"),
                block.chainid,
                proxy
            )
        );
    }

    function _requireAllowedChain() internal view {
        if (block.chainid != 31337 && block.chainid != TEMPO_TESTNET) revert ChainNotAllowed(block.chainid);
    }

    function _implementationOf(address proxy) internal view returns (address) {
        return address(uint160(uint256(vm.load(proxy, IMPLEMENTATION_SLOT))));
    }

    function _precheck(address proxy, address recorded, address sender) internal view {
        if (proxy.code.length == 0) revert NoCodeAtProxy(proxy);
        address onChain = _implementationOf(proxy);
        if (onChain != recorded) revert StaleDeploymentFile(recorded, onChain);
        address owner = WorkSettlement(proxy).owner();
        if (owner != sender) revert NotOwner(sender, owner);
    }

    function _snapshot(WorkSettlement ws) internal view returns (Snapshot memory) {
        return Snapshot({
            owner: ws.owner(),
            pendingOwner: ws.pendingOwner(),
            treasury: ws.treasury(),
            feeBps: ws.feeBps(),
            trustedWindow: ws.trustedWindow(),
            paused: ws.paused()
        });
    }

    function _upgrade(address proxy, address[] memory tokens) internal returns (Result memory r) {
        WorkSettlement ws = WorkSettlement(proxy);
        r.settlement = proxy;
        r.previousImplementation = _implementationOf(proxy);
        bytes32 before = keccak256(abi.encode(_snapshot(ws)));
        WorkSettlement implementation = new WorkSettlement();
        ws.upgradeToAndCall(address(implementation), abi.encodeCall(WorkSettlement.initializeTotals, (tokens)));
        r.implementation = address(implementation);
        if (_implementationOf(proxy) != r.implementation) revert UpgradeDidNotTakeEffect();
        if (keccak256(abi.encode(_snapshot(ws))) != before) revert StateChanged();
        if (ws.domainSeparator() != expectedDomainSeparator(proxy)) revert UnexpectedDomainSeparator();
        if (ws.flatFee() != 0 || ws.maxCreditPerAccount() != 0 || ws.maxTotalPerToken() != 0) {
            revert UnexpectedFeeOrCaps();
        }
        for (uint256 i; i < tokens.length; ++i) {
            uint256 total = ws.totalCredit(tokens[i]);
            uint256 balance = IERC20(tokens[i]).balanceOf(proxy);
            if (total != balance) revert TotalNotInitialized(tokens[i], total, balance);
        }
    }
}
