// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Script} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {stdJson} from "forge-std/StdJson.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";

/**
 * @title Upgrade
 * @dev Deploys a new WorkSettlement implementation and points the proxy recorded in
 *      deployments/<chainId>.json at it with `upgradeToAndCall(implementation, "")`.
 *
 *      Chains: 31337 and 42431 (Tempo testnet) only. The sender must be the proxy's owner; this and the
 *      state of the file are checked before anything is sent:
 *        - the file's `settlement` has code and its ERC-1967 implementation slot equals the file's
 *          `implementation` (a stale file is refused);
 *        - the sender is `owner()`.
 *      After the upgrade the script checks that the slot holds the new implementation and that owner,
 *      treasury, fee, trusted window, pause flag and EIP-712 domain separator are what they were.
 *
 *      The storage layout is not checked here: run tools/storage-layout-diff.sh first.
 *
 *      Simulation (nothing is sent, the file is not touched):
 *        forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --sender <owner address>
 *      Upgrade, by the owner:
 *        forge script script/Upgrade.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <name> --broadcast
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
        bytes32 domainSeparator;
    }

    error ChainNotAllowed(uint256 chainId);
    error NoCodeAtProxy(address proxy);
    error StaleDeploymentFile(address recorded, address onChain);
    error NotOwner(address sender, address owner);
    error UpgradeDidNotTakeEffect();
    error StateChanged();

    function run() external returns (Result memory r) {
        _requireAllowedChain();
        string memory path = deploymentPath(block.chainid);
        string memory json = vm.readFile(path);
        address proxy = json.readAddress(".settlement");
        address recorded = json.readAddress(".implementation");
        _precheck(proxy, recorded, msg.sender);
        vm.startBroadcast();
        r = _upgrade(proxy);
        vm.stopBroadcast();
        if (vm.isContext(VmSafe.ForgeContext.ScriptBroadcast)) write(path, json, r);
    }

    /// @dev The same upgrade pranked as `sender`, without broadcasting or touching a file, for
    ///      test/UpgradeScript.t.sol.
    function simulate(address proxy, address recordedImplementation, address sender)
        external
        returns (Result memory r)
    {
        _requireAllowedChain();
        _precheck(proxy, recordedImplementation, sender);
        vm.startPrank(sender);
        r = _upgrade(proxy);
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
            paused: ws.paused(),
            domainSeparator: ws.domainSeparator()
        });
    }

    function _upgrade(address proxy) internal returns (Result memory r) {
        WorkSettlement ws = WorkSettlement(proxy);
        r.settlement = proxy;
        r.previousImplementation = _implementationOf(proxy);
        bytes32 before = keccak256(abi.encode(_snapshot(ws)));
        WorkSettlement implementation = new WorkSettlement();
        ws.upgradeToAndCall(address(implementation), "");
        r.implementation = address(implementation);
        if (_implementationOf(proxy) != r.implementation) revert UpgradeDidNotTakeEffect();
        if (keccak256(abi.encode(_snapshot(ws))) != before) revert StateChanged();
    }
}
