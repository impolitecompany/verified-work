// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

/**
 * @title IReputationSink
 * @dev Minimal adapter interface between AgreementEvaluator and a reputation system.
 *      This is NOT the ERC-8004 reputation registry ABI. A real deployment needs an adapter
 *      contract that implements this interface and translates each outcome into whatever the
 *      registry expects. That adapter is future work; no such adapter exists in this repo.
 */
interface IReputationSink {
    /// @notice Records one provider outcome for one job.
    /// @param jobId        ERC-8183 job id (also the SPEC jobId).
    /// @param provider     Provider the outcome is about.
    /// @param taskClass    Task class of the job.
    /// @param paid         True if the provider was paid for this job.
    /// @param matchedFinal True if the provider's answer hash equals the job's final answer hash.
    function recordOutcome(uint256 jobId, address provider, bytes32 taskClass, bool paid, bool matchedFinal) external;
}
