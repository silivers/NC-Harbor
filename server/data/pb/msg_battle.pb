
ßB
message/msg_battle.protoproto_csmsgmessage/error_code.protoobject/object.protoobject/input_cmd.protoobject/battle_role.protoobject/exploration.protomessage/sync.protomessage/define.protoobject/avatar.protoobject/dungeon.protoobject/common.protoobject/effect.proto"h

BattleWave
total (Rtotal
cur (Rcur
scene (Rscene
	crazyTime (R	crazyTime"˚
SC_BATTLE_NtfEnter
	dungeonId (R	dungeonId+
wave (2.proto_csmsg.BattleWaveRwave=
role (2).proto_csmsg.SC_BATTLE_NtfEnter.RoleEntryRrole2
player (2.proto_object.BattlePlayerRplayer
treeId (RtreeIdC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffF
algData (2,.proto_csmsg.SC_BATTLE_NtfEnter.AlgDataEntryRalgDataL
	buffGroup (2..proto_csmsg.SC_BATTLE_NtfEnter.BuffGroupEntryR	buffGroup5
fairy	 (2.proto_object.BattleFairyStaticRfairy0
epEffect
 (2.proto_object.EffectRepEffectQ
	RoleEntry
key (Rkey.
value (2.proto_object.BattleRoleRvalue:8:
AlgDataEntry
key (Rkey
value (Rvalue:8<
BuffGroupEntry
key (Rkey
value (Rvalue:8"â
SC_BATTLE_NtfWaveStep+
wave (2.proto_csmsg.BattleWaveRwaveC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"Æ
SC_BATTLE_NtfOverRewards
result (RresultC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff[
innerRewards (27.proto_csmsg.SC_BATTLE_NtfOverRewards.InnerRewardsEntryRinnerRewardsX
overRewards (26.proto_csmsg.SC_BATTLE_NtfOverRewards.OverRewardsEntryRoverRewardsU

firstClear (25.proto_csmsg.SC_BATTLE_NtfOverRewards.FirstClearEntryR
firstClear
totalExp (RtotalExp[
extraRewards (27.proto_csmsg.SC_BATTLE_NtfOverRewards.ExtraRewardsEntryRextraRewards[
heroIntimacy	 (27.proto_csmsg.SC_BATTLE_NtfOverRewards.HeroIntimacyEntryRheroIntimacyN
"activityDailyChallengeDungeonScore
 (R"activityDailyChallengeDungeonScore?
	challenge (2!.proto_object.ChallengeModeFinishR	challenge?
InnerRewardsEntry
key (Rkey
value (Rvalue:8>
OverRewardsEntry
key (Rkey
value (Rvalue:8=
FirstClearEntry
key (Rkey
value (Rvalue:8?
ExtraRewardsEntry
key (Rkey
value (Rvalue:8?
HeroIntimacyEntry
key (Rkey
value (Rvalue:8"£
SC_BATTLE_NtfMonsterData
form (RformC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffC
data (2/.proto_csmsg.SC_BATTLE_NtfMonsterData.DataEntryRdata2
reward (2.proto_object.CommonRewardRreward
battleId (RbattleIdF
grids (20.proto_csmsg.SC_BATTLE_NtfMonsterData.GridsEntryRgrids(
specialDeployId (RspecialDeployId
redeploy (RredeployQ
	DataEntry
key (Rkey.
value (2.proto_object.BattleRoleRvalue:88

GridsEntry
key (Rkey
value (Rvalue:8"m
SC_BATTLE_NtfAlgData
alg (RalgC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"É
CS_BATTLE_BattleSettleA
hero (2-.proto_csmsg.CS_BATTLE_BattleSettle.HeroEntryRhero
win (Rwin,
misc (2.proto_object.SettleMiscRmisc/
valid (2.proto_object.SettleValidRvalid
hmp (Rhmp
mp (RmpJ
monster (20.proto_csmsg.CS_BATTLE_BattleSettle.MonsterEntryRmonster
tdmp (RtdmpV
tdHeroCoord	 (24.proto_csmsg.CS_BATTLE_BattleSettle.TdHeroCoordEntryRtdHeroCoordJ
tdHpPer
 (20.proto_csmsg.CS_BATTLE_BattleSettle.TdHpPerEntryRtdHpPer

eplGoldNum (R
eplGoldNum7
	HeroEntry
key (Rkey
value (Rvalue:8:
MonsterEntry
key (Rkey
value (Rvalue:8>
TdHeroCoordEntry
key (Rkey
value (Rvalue:8:
TdHpPerEntry
key (Rkey
value (Rvalue:8"á
SC_BATTLE_BattleSettle(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"'
CS_BATTLE_AlgSelect
idx (Ridx"Ñ
SC_BATTLE_AlgSelect(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"
CS_BATTLE_AlgGiveUp"Ñ
SC_BATTLE_AlgGiveUp(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"¢
CS_BATTLE_StartBattleWithFormH
data (24.proto_csmsg.CS_BATTLE_StartBattleWithForm.DataEntryRdata7
	DataEntry
key (Rkey
value (Rvalue:8"¢
SC_BATTLE_StartBattleWithForm(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff
seed (Rseed"
CS_BATTLE_Quit"
SC_BATTLE_Quit(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"
CS_BATTLE_Restart"Ç
SC_BATTLE_Restart(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"º
CS_BATTLE_DungeonEnter
stageId (RstageId6
formInfo (2.proto_csmsg.formationInfoRformInfoP
	chipGroup (22.proto_csmsg.CS_BATTLE_DungeonEnter.ChipGroupEntryR	chipGroup"
activateDrop (RactivateDrop
starting (Rstarting

substitute (R
substitute 
autoDecoAth (RautoDecoAth>
	challenge (2 .proto_object.ChallengeModeEnterR	challenge<
ChipGroupEntry
key (Rkey
value (Rvalue:8"’
SC_BATTLE_DungeonEnter(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff.
ab (2.proto_object.Avatar.briefElemRab
	astHeroId (R	astHeroId"û
CS_BATTLE_FormationFresh6
formInfo (2.proto_csmsg.formationInfoRformInfo0
commandSkillChanged (RcommandSkillChangedX
heroChanged (26.proto_csmsg.CS_BATTLE_FormationFresh.HeroChangedEntryRheroChanged>
HeroChangedEntry
key (Rkey
value (Rvalue:8"Ω
SC_BATTLE_FormationFresh(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff;
roleSync (2.proto_object.EplBattleRoleSyncRroleSyncA
fairyStatic (2.proto_object.BattleFairyStaticRfairyStatic2
player (2.proto_object.BattlePlayerRplayer"™
CS_BATTLE_SelectChipGroupP
selected (24.proto_csmsg.CS_BATTLE_SelectChipGroup.SelectedEntryRselected;
SelectedEntry
key (Rkey
value (Rvalue:8"ä
SC_BATTLE_SelectChipGroup(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"2
CS_BATTLE_OpeningAlgSelect
algId (RalgId"±
SC_BATTLE_OpeningAlgSelect(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff$
selectedCount (RselectedCount"3
CS_DailyDungeon_Quick
moduleId (RmoduleId"…
SC_DailyDungeon_Quick(
ret (2.proto_csmsg.ErrorCodeRretA
dungeonElem (2.proto_object.QuickDailyDungeonRdungeonElemC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"é
SC_Dungeon_SyncData2
quickChallengeModule (RquickChallengeModuleC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"ä
CS_Dungeon_Quick
	dungeonId (R	dungeonId
time (Rtime"
activateDrop (RactivateDrop 
autoDecoAth (RautoDecoAth"˘
SC_Dungeon_Quick(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffD
rewards (2*.proto_csmsg.SC_Dungeon_Quick.RewardsEntryRrewards;
DZDK (2'.proto_csmsg.SC_Dungeon_Quick.DZDKEntryRDZDK:
RewardsEntry
key (Rkey
value (Rvalue:87
	DZDKEntry
key (Rkey
value (Rvalue:8"Z
CS_Activity_DungeonGroup_Reset
	actLongId (R	actLongId
moduleId (RmoduleId"è
SC_Activity_DungeonGroup_Reset(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"∞
CS_Activity_DungeonGroup_Enter
	actLongId (R	actLongId
	dungeonId (R	dungeonId
moduleId (RmoduleId6
formInfo (2.proto_csmsg.formationInfoRformInfo"è
SC_Activity_DungeonGroup_Enter(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"\
 CS_Activity_DungeonGroup_Restore
	actLongId (R	actLongId
moduleId (RmoduleId"ë
 SC_Activity_DungeonGroup_Restore(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffBZproto/proto_csmsgbproto3