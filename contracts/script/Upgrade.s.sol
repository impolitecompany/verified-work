// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Script} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";

import {AgreementEvaluator} from "../src/AgreementEvaluator.sol";
import {Deploy} from "./Deploy.s.sol";

/**
 * @title Upgrade
 * @dev Replaces the implementation behind an existing AgreementEvaluator proxy with a fresh build of
 *      src/AgreementEvaluator.sol: deploys the new implementation, then calls `upgradeToAndCall(impl, "")` on
 *      the proxy whose address is read from deployments/<chainId>.json (key `evaluator`).
 *
 *      Same rules as Deploy.s.sol: no secrets, no environment variables, the signer comes from forge at run
 *      time (`--account <keystore name>`), nothing is sent without `--broadcast`, and every chain that is
 *      not a local node or a listed testnet is refused. The signer must be the proxy's current owner.
 *
 *      The script never writes deployments/<chainId>.json. It records what it did in
 *      deployments/<chainId>.upgrade.json; update `evaluatorImplementation` in the main file by hand once the
 *      transactions are confirmed.
 *
 *      Before upgrading, run `make storage-check`: the new implementation must be storage-compatible with the
 *      one it replaces. This script cannot check that. It does check that every setting readable through the
 *      proxy (owner, pending owner, escrow, token, seat, sink, windows, treasury, fee) is unchanged by the
 *      upgrade, and reverts otherwise.
 *
 *      Simulation of the real upgrade (sends nothing):
 *        forge script script/Upgrade.s.sol --rpc-url <url> --sender <owner address>
 *      Self-contained dry run on a local anvil (what `make upgrade-dry-run` does; deploys a throwaway stack
 *      in the simulation and upgrades it):
 *        forge script script/Upgrade.s.sol --sig "dryRun()" --rpc-url http://127.0.0.1:8545 --sender <address>
 */
contract Upgrade is Script {
    /// @dev ERC-1967 implementation slot: keccak256("eip1967.proxy.implementation") - 1.
    bytes32 internal constant IMPLEMENTATION_SLOT = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;

    struct Result {
        address evaluator;
        address owner;
        address previousImplementation;
        address newImplementation;
    }

    error ChainNotAllowed(uint256 chainId);
    error NotAProxy(address evaluator);
    error NotOwner(address sender, address owner);
    error SettingsChanged();
    error ImplementationNotSet();

    function run() external returns (Result memory r) {
        _requireAllowedChain();
        address evaluator = evaluatorFrom(deploymentPath());
        vm.startBroadcast();
        r = _upgrade(evaluator, msg.sender);
        vm.stopBroadcast();
        _write(r);
    }

    /// @dev The same upgrade without broadcasting or writing a file, for test/UpgradeScript.t.sol.
    function simulate(address evaluator, address sender) external returns (Result memory r) {
        _requireAllowedChain();
        vm.startPrank(sender);
        r = _upgrade(evaluator, sender);
        vm.stopPrank();
    }

    /// @dev Local node only: deploys a throwaway stack with Deploy.s.sol's logic and upgrades it, all inside
    ///      the simulation. Reads and writes no file.
    function dryRun() external returns (Result memory r) {
        if (block.chainid != 31337) revert ChainNotAllowed(block.chainid);
        Deploy.Deployment memory d = new Deploy().simulate(msg.sender);
        vm.startPrank(msg.sender);
        r = _upgrade(d.evaluator, msg.sender);
        vm.stopPrank();
    }

    function deploymentPath() public view returns (string memory) {
        return string.concat("deployments/", vm.toString(block.chainid), ".json");
    }

    function evaluatorFrom(string memory path) public view returns (address) {
        return vm.parseJsonAddress(vm.readFile(path), ".evaluator");
    }

    function _requireAllowedChain() internal view {
        uint256 id = block.chainid;
        // the same list as Deploy.s.sol: anvil / hardhat, Sepolia, Base Sepolia, Arbitrum Sepolia, OP Sepolia,
        // Arc testnet, Tempo testnet
        if (
            id != 31337 && id != 11155111 && id != 84532 && id != 421614 && id != 11155420 && id != 5042002
                && id != 42431
        ) {
            revert ChainNotAllowed(id);
        }
    }

    function _upgrade(address evaluator, address sender) internal returns (Result memory r) {
        AgreementEvaluator proxy = AgreementEvaluator(evaluator);
        r.evaluator = evaluator;
        r.previousImplementation = _implementation(evaluator);
        if (evaluator.code.length == 0 || r.previousImplementation == address(0)) revert NotAProxy(evaluator);
        r.owner = proxy.owner();
        if (r.owner != sender) revert NotOwner(sender, r.owner);
        bytes32 before = _settings(proxy);

        AgreementEvaluator implementation = new AgreementEvaluator();
        proxy.upgradeToAndCall(address(implementation), "");

        r.newImplementation = address(implementation);
        if (_implementation(evaluator) != r.newImplementation) revert ImplementationNotSet();
        if (_settings(proxy) != before) revert SettingsChanged();
    }

    function _implementation(address proxy) internal view returns (address) {
        return address(uint160(uint256(vm.load(proxy, IMPLEMENTATION_SLOT))));
    }

    function _settings(AgreementEvaluator proxy) internal view returns (bytes32) {
        return keccak256(
            abi.encode(
                proxy.owner(),
                proxy.pendingOwner(),
                proxy.escrow(),
                proxy.token(),
                proxy.seat(),
                proxy.reputationSink(),
                proxy.trustedWindow(),
                proxy.settleWindow(),
                proxy.treasury(),
                proxy.feeBps()
            )
        );
    }

    function _write(Result memory r) internal {
        string memory k = "upgrade";
        vm.serializeUint(k, "chainId", block.chainid);
        vm.serializeBool(k, "broadcast", vm.isContext(VmSafe.ForgeContext.ScriptBroadcast));
        vm.serializeAddress(k, "evaluator", r.evaluator);
        vm.serializeAddress(k, "owner", r.owner);
        vm.serializeAddress(k, "previousImplementation", r.previousImplementation);
        string memory json = vm.serializeAddress(k, "newImplementation", r.newImplementation);
        vm.writeJson(json, string.concat("deployments/", vm.toString(block.chainid), ".upgrade.json"));
    }
}
