
Á
 message/msg_reinforce_card.protoproto_csmsgmessage/error_code.protomessage/sync.protoobject/reinforce_card.proto"2
CS_ReinforceCard_Upgrade
itemId (RitemId"â
SC_ReinforceCard_Upgrade(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"z
CS_Reinforce_Drawcards"
drawcardsNum (RdrawcardsNum

activityId (R
activityId
	packageId (R	packageId"ü
SC_Reinforce_Drawcards(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffV
rewardCards (24.proto_csmsg.SC_Reinforce_Drawcards.RewardCardsEntryRrewardCards>
RewardCardsEntry
key (Rkey
value (Rvalue:8"3
CS_GetFactorCards

activityId (R
activityId"
SC_GetFactorCards(
ret (2.proto_csmsg.ErrorCodeRretQ
factorCards (2/.proto_csmsg.SC_GetFactorCards.FactorCardsEntryRfactorCards^
FactorCardsEntry
key (Rkey4
value (2.proto_object.FactorCardIdElemRvalue:8"w
CS_FactorCard_SaveFresh

activityId (R
activityId
isSave (RisSave$
replaceCardId (RreplaceCardId"C
SC_FactorCard_SaveFresh(
ret (2.proto_csmsg.ErrorCodeRret"5
CS_Quest_Reinforce_Over
position (Rposition"É
SC_Quest_Reinforce_Over>

factorCard (2.proto_object.FactorCardIdElemR
factorCard(
ret (2.proto_csmsg.ErrorCodeRret"ç
CS_Reinforce_StartList

activityId (R
activityIdS
factorCardStartData (2!.proto_object.FactorCardStartDataRfactorCardStartData"B
SC_Reinforce_StartList(
ret (2.proto_csmsg.ErrorCodeRret";
CS_GetReinforce_StartList

activityId (R
activityId"ö
SC_GetReinforce_StartListS
factorCardStartData (2!.proto_object.FactorCardStartDataRfactorCardStartData(
ret (2.proto_csmsg.ErrorCodeRret"«
CS_HighExploration_Reward

activityId (R
activityId
stageId (RstageId
drawAll (RdrawAll*
rewardStageScore (RrewardStageScore*
rewardStageLayer (RrewardStageLayer"ï
SC_HighExploration_RewardM
rewards (23.proto_csmsg.SC_HighExploration_Reward.RewardsEntryRrewards(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff:
RewardsEntry
key (Rkey
value (Rvalue:8"5
CS_ReinforceCard_UpgradeMax
itemId (RitemId"å
SC_ReinforceCard_UpgradeMax(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"ì
CS_Reinforce_ListReName

activityId (R
activityId
groupId (RgroupId
name (	Rname*
ioValidParseCode (RioValidParseCode"à
SC_Reinforce_ListReName(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"b
CS_SetAssisFactorCards

activityId (R
activityId
cardId (RcardId
idx (Ridx"á
SC_SetAssisFactorCards(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"6
CS_AssisFactorReward

activityId (R
activityId"Ö
SC_AssisFactorReward(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"$
"CS_ActivityAnniv24_LastHistoryData"Å
"SC_ActivityAnniv24_LastHistoryDataP
cards (2:.proto_csmsg.SC_ActivityAnniv24_LastHistoryData.CardsEntryRcardsk
factorCardElem (2C.proto_csmsg.SC_ActivityAnniv24_LastHistoryData.FactorCardElemEntryRfactorCardElemY

CardsEntry
key (Rkey5
value (2.proto_object.ReinforceCardElemRvalue:8A
FactorCardElemEntry
key (Rkey
value (Rvalue:8BZproto/proto_csmsgbproto3