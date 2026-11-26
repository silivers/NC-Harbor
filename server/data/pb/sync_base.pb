
Ûé
message/sync_base.protoproto_csmsgobject/arithmetic.protoobject/building.protoobject/effector.protoobject/exploration.protoobject/object.protoobject/hero.protoobject/factory.protoobject/mail.protoobject/quest.protoobject/counter.protoobject/timing_product.protoobject/backpack.protoobject/enum.protoobject/intimacy.protoobject/battlepass.protoobject/month_card.protoobject/activity.protoobject/lottery.protoobject/avatar.protoobject/dungeon.protoobject/sector.protoobject/hero_talent.protoobject/effect.protoobject/recharge.protoobject/activity_winter23.protoobject/fight_object.protoobject/card.protoobject/activity_season.protoobject/activity_spring.protoobject/milestone.protoobject/fairy.protoobject/activity_blackhole.proto%object/activity_daily_challenge.protoobject/friend.proto!object/activity_steins_gate.proto"object/activity_hard_dungeon.protoobject/activity_general.protoobject/activity_bound.protoobject/activity_anniv24.proto"ù
SC_ACHIEVEMENT_SyncUpdateDiffr
levelRewradsPicked (2B.proto_csmsg.SC_ACHIEVEMENT_SyncUpdateDiff.LevelRewradsPickedEntryRlevelRewradsPickedx
questFinishedRecords (2D.proto_csmsg.SC_ACHIEVEMENT_SyncUpdateDiff.QuestFinishedRecordsEntryRquestFinishedRecordsE
LevelRewradsPickedEntry
key (Rkey
value (Rvalue:8G
QuestFinishedRecordsEntry
key (Rkey
value (Rvalue:8"ß
SC_ATH_SyncUpdateDiffO
	updateAth (21.proto_csmsg.SC_ATH_SyncUpdateDiff.UpdateAthEntryR	updateAthO
	deleteAth (21.proto_csmsg.SC_ATH_SyncUpdateDiff.DeleteAthEntryR	deleteAthC
slots (2-.proto_csmsg.SC_ATH_SyncUpdateDiff.SlotsEntryRslotsL
heroSlot (20.proto_csmsg.SC_ATH_SyncUpdateDiff.HeroSlotEntryRheroSlotZ
UpdateAthEntry
key (Rkey2
value (2.proto_object.ArithmeticElemRvalue:8<
DeleteAthEntry
key (Rkey
value (Rvalue:8Z

SlotsEntry
key (Rkey6
value (2 .proto_object.ArithmeticSlotElemRvalue:8c
HeroSlotEntry
key (Rkey<
value (2&.proto_object.ArithmeticGroup.slotInfoRvalue:8"
SC_BUILDING_SyncUpdateDiff2
update (2.proto_object.BuildingBaseRupdateK
delete (23.proto_csmsg.SC_BUILDING_SyncUpdateDiff.DeleteEntryRdeleteW

areaUpdate (27.proto_csmsg.SC_BUILDING_SyncUpdateDiff.AreaUpdateEntryR
areaUpdate9
DeleteEntry
key (Rkey
value (Rvalue:8=
AreaUpdateEntry
key (Rkey
value (Rvalue:8"ƒ
SC_EFFECTOR_RGSyncUpdateDiff;
update (2#.proto_object.ResourceGeneratorBaseRupdateS
rgDelete (27.proto_csmsg.SC_EFFECTOR_RGSyncUpdateDiff.RgDeleteEntryRrgDelete?
autoRg (2'.proto_object.AutoResourceGeneratorBaseRautoRgV
	argDelete (28.proto_csmsg.SC_EFFECTOR_RGSyncUpdateDiff.ArgDeleteEntryR	argDelete;
RgDeleteEntry
key (Rkey
value (Rvalue:8<
ArgDeleteEntry
key (Rkey
value (Rvalue:8"›
SC_ENDLESS_SyncUpdateDiffS
	completed (25.proto_csmsg.SC_ENDLESS_SyncUpdateDiff.CompletedEntryR	completedh
processingUpdate (2<.proto_csmsg.SC_ENDLESS_SyncUpdateDiff.ProcessingUpdateEntryRprocessingUpdate<
CompletedEntry
key (Rkey
value (Rvalue:8C
ProcessingUpdateEntry
key (Rkey
value (Rvalue:8"Ä
SC_EXPLORATION_SyncUpdateDiff:
epMap (2$.proto_object.EXPLORATION_Map_DetailRepMap=
epOp (2).proto_object.Exploration_Operator_DetailRepOp=
epGrid (2%.proto_object.Exploration_Grid_DetailRepGrid?
epNext (2'.proto_object.EXPLORATION_NextMap_BriefRepNextI

epBackpack (2).proto_object.EXPLORATION_Backpack_DetailR
epBackpack/
epBuff (2.proto_object.BuffGroupRepBuffI

epResident (2).proto_object.Exploration_Resident_DetailR
epResidentO
epBattleGrid	 (2+.proto_object.Exploration_BattleGrid_DetailRepBattleGridD

epStmGoods
 (2$.proto_object.ExplorationStmGoodElemR
epStmGoodsE
	epRoleDyc (2'.proto_object.ExplorationBattleRoleDyncR	epRoleDyc<
epClock (2".proto_object.ExplorationOverclockRepClock?
epCommon (2#.proto_object.ExplorationCommonDataRepCommon
	epWCscore (R	epWCscore"
syncTransfer (RsyncTransfer"Ñ
SC_FACTORY_SyncUpdateDiffJ
update (22.proto_csmsg.SC_FACTORY_SyncUpdateDiff.UpdateEntryRupdateJ
delete (22.proto_csmsg.SC_FACTORY_SyncUpdateDiff.DeleteEntryRdeletee
updateLastOrder (2;.proto_csmsg.SC_FACTORY_SyncUpdateDiff.UpdateLastOrderEntryRupdateLastOrderQ
UpdateEntry
key (Rkey,
value (2.proto_object.WorkshopRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8Z
UpdateLastOrderEntry
key (Rkey,
value (2.proto_object.WorkshopRvalue:8"‹
SC_HERO_SyncUpdateDiffG
update (2/.proto_csmsg.SC_HERO_SyncUpdateDiff.UpdateEntryRupdateS

updateSkin (23.proto_csmsg.SC_HERO_SyncUpdateDiff.UpdateSkinEntryR
updateSkinM
UpdateEntry
key (Rkey(
value (2.proto_object.HeroRvalue:8U
UpdateSkinEntry
key (Rkey,
value (2.proto_object.HeroSkinRvalue:8"∫
SC_MAIL_SyncUpdateDiffG
update (2/.proto_csmsg.SC_MAIL_SyncUpdateDiff.UpdateEntryRupdateG
delete (2/.proto_csmsg.SC_MAIL_SyncUpdateDiff.DeleteEntryRdeleteS
UpdateEntry
key (Rkey.
value (2.proto_object.MailDetailRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8"Ÿ
SC_QUEST_SyncUpdateDiffH
update (20.proto_csmsg.SC_QUEST_SyncUpdateDiff.UpdateEntryRupdateH
delete (20.proto_csmsg.SC_QUEST_SyncUpdateDiff.DeleteEntryRdeleteN
UpdateEntry
key (Rkey)
value (2.proto_object.QuestRvalue:8Z
DeleteEntry
key (Rkey5
value (2.proto_object.QuestDeleteReasonRvalue:8"ª
SC_SECTOR_SyncUpdateDiffI
update (21.proto_csmsg.SC_SECTOR_SyncUpdateDiff.UpdateEntryRupdatej
updateStageRecord (2<.proto_csmsg.SC_SECTOR_SyncUpdateDiff.UpdateStageRecordEntryRupdateStageRecorda
challengeQuest (29.proto_csmsg.SC_SECTOR_SyncUpdateDiff.ChallengeQuestEntryRchallengeQuestZ
UpdateEntry
key (Rkey5
value (2.proto_object.DungeonStageStateRvalue:8f
UpdateStageRecordEntry
key (Rkey6
value (2 .proto_object.SectorGroup.recordRvalue:8A
ChallengeQuestEntry
key (Rkey
value (Rvalue:8"ƒ
SC_COUNTER_SyncUpdateDiffJ
update (22.proto_csmsg.SC_COUNTER_SyncUpdateDiff.UpdateEntryRupdateJ
delete (22.proto_csmsg.SC_COUNTER_SyncUpdateDiff.DeleteEntryRdeleteT
UpdateEntry
key (Rkey/
value (2.proto_object.CounterElemRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8"¥
SC_FUNCTION_SyncUpdateDiffN
updates (24.proto_csmsg.SC_FUNCTION_SyncUpdateDiff.UpdatesEntryRupdatesN
deletes (24.proto_csmsg.SC_FUNCTION_SyncUpdateDiff.DeletesEntryRdeletes:
UpdatesEntry
key (Rkey
value (Rvalue:8:
DeletesEntry
key (Rkey
value (Rvalue:8"ê
ResourceCurrencyDiff?
data (2+.proto_csmsg.ResourceCurrencyDiff.DataEntryRdata7
	DataEntry
key (Rkey
value (Rvalue:8"‘
BackpackItemConvertInfo
itemId (RitemId
itemNum (RitemNumK
product (21.proto_csmsg.BackpackItemConvertInfo.ProductEntryRproduct:
ProductEntry
key (Rkey
value (Rvalue:8"Õ
ResourceBackpackDiffH
updates (2..proto_csmsg.ResourceBackpackDiff.UpdatesEntryRupdatesH
deletes (2..proto_csmsg.ResourceBackpackDiff.DeletesEntryRdeletesK
updateTL (2/.proto_csmsg.ResourceBackpackDiff.UpdateTLEntryRupdateTLZ
randomPackage (24.proto_csmsg.ResourceBackpackDiff.RandomPackageEntryRrandomPackageK
overflow (2/.proto_csmsg.ResourceBackpackDiff.OverflowEntryRoverflowN
UpdatesEntry
key (Rkey(
value (2.proto_object.ItemRvalue:8:
DeletesEntry
key (Rkey
value (Rvalue:8T
UpdateTLEntry
key (Rkey-
value (2.proto_object.TimeLimitRvalue:8f
RandomPackageEntry
key (Rkey:
value (2$.proto_csmsg.BackpackItemConvertInfoRvalue:8a
OverflowEntry
key (Rkey:
value (2$.proto_csmsg.BackpackItemConvertInfoRvalue:8"ò
ResourceLineResourceDiffC
data (2/.proto_csmsg.ResourceLineResourceDiff.DataEntryRdata7
	DataEntry
key (Rkey
value (Rvalue:8"+
ResourceGlobalExpDiff
data (Rdata"ö
SC_RESOURCE_SyncUpdateDiff=
currency (2!.proto_csmsg.ResourceCurrencyDiffRcurrency=
backpack (2!.proto_csmsg.ResourceBackpackDiffRbackpack"7
UserLevelDiff
level (Rlevel
exp (Rexp"ü
UserDocDiff
avatar (Ravatar 
avatarFrame (RavatarFrame
	signature (	R	signature
sex (Rsex&
backgroudPlate (RbackgroudPlate"6
UserStmDiff'
stm (2.proto_object.StaminaRstm"é
UserSKillDiffA
updates (2'.proto_csmsg.UserSKillDiff.UpdatesEntryRupdates:
UpdatesEntry
key (Rkey
value (Rvalue:8"ò
SC_SyncUserBaseDiff0
level (2.proto_csmsg.UserLevelDiffRlevel*
stm (2.proto_csmsg.UserStmDiffRstm0
skill (2.proto_csmsg.UserSKillDiffRskill*
doc (2.proto_csmsg.UserDocDiffRdocE
point (2/.proto_object.UserBrief.UserBase.assistantPointRpoint"Ú
AlgDiffModule>
update (2&.proto_csmsg.AlgDiffModule.UpdateEntryRupdate>
delete (2&.proto_csmsg.AlgDiffModule.DeleteEntryRdeleteG
	tmpUpdate (2).proto_csmsg.AlgDiffModule.TmpUpdateEntryR	tmpUpdateG
	tmpDelete (2).proto_csmsg.AlgDiffModule.TmpDeleteEntryR	tmpDeleteS
tmpBuffUpdate (2-.proto_csmsg.AlgDiffModule.TmpBuffUpdateEntryRtmpBuffUpdateS
tmpBuffDelete (2-.proto_csmsg.AlgDiffModule.TmpBuffDeleteEntryRtmpBuffDeleteM
fairyUpdate (2+.proto_csmsg.AlgDiffModule.FairyUpdateEntryRfairyUpdate 
fairyDelete (RfairyDelete9
UpdateEntry
key (Rkey
value (Rvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8<
TmpUpdateEntry
key (Rkey
value (Rvalue:8<
TmpDeleteEntry
key (Rkey
value (Rvalue:8@
TmpBuffUpdateEntry
key (Rkey
value (Rvalue:8@
TmpBuffDeleteEntry
key (Rkey
value (Rvalue:8>
FairyUpdateEntry
key (Rkey
value (Rvalue:8"¨
SC_BATTLE_NtfAlgDiff?
diff (2+.proto_csmsg.SC_BATTLE_NtfAlgDiff.DiffEntryRdiffS
	DiffEntry
key (Rkey0
value (2.proto_csmsg.AlgDiffModuleRvalue:8"∏
SC_INTIMACY_SyncDiffE
update (2-.proto_csmsg.SC_INTIMACY_SyncDiff.UpdateEntryRupdateY
UpdateEntry
key (Rkey4
value (2.proto_object.IntimacyHeroElemRvalue:8"º
SC_HERO_TALENT_SyncDiffH
update (20.proto_csmsg.SC_HERO_TALENT_SyncDiff.UpdateEntryRupdateW
UpdateEntry
key (Rkey2
value (2.proto_object.HeroTalentElemRvalue:8"π
SC_MONTH_CARD_SyncDiffG
update (2/.proto_csmsg.SC_MONTH_CARD_SyncDiff.UpdateEntryRupdateV
UpdateEntry
key (Rkey1
value (2.proto_object.MonthCardInfoRvalue:8"∫
SC_BATTLEPASS_SyncDiffG
update (2/.proto_csmsg.SC_BATTLEPASS_SyncDiff.UpdateEntryRupdateW
UpdateEntry
key (Rkey2
value (2.proto_object.BattlepassInfoRvalue:8"∂
SC_ACTIVITY_SyncDiffE
update (2-.proto_csmsg.SC_ACTIVITY_SyncDiff.UpdateEntryRupdateE
delete (2-.proto_csmsg.SC_ACTIVITY_SyncDiff.DeleteEntryRdeleteU
UpdateEntry
key (Rkey0
value (2.proto_object.activityElemRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8"◊
SC_LOTTERY_SyncDiffD
update (2,.proto_csmsg.SC_LOTTERY_SyncDiff.UpdateEntryRupdaten
specialMissFixUpdate (2:.proto_csmsg.SC_LOTTERY_SyncDiff.SpecialMissFixUpdateEntryRspecialMissFixUpdateA
recordUpdates (2.proto_object.LotteryRecordRrecordUpdatesY
UpdateEntry
key (Rkey4
value (2.proto_object.LotteryStatisticRvalue:8l
SpecialMissFixUpdateEntry
key (Rkey9
value (2#.proto_object.LotterySpecialMissFixRvalue:8"Ñ
SC_FRIEND_SyncDiffU
friendUpdate (21.proto_csmsg.SC_FRIEND_SyncDiff.FriendUpdateEntryRfriendUpdateR
blackUpdate (20.proto_csmsg.SC_FRIEND_SyncDiff.BlackUpdateEntryRblackUpdateU
friendDelete (21.proto_csmsg.SC_FRIEND_SyncDiff.FriendDeleteEntryRfriendDeleteR
blackDelete (20.proto_csmsg.SC_FRIEND_SyncDiff.BlackDeleteEntryRblackDelete[
applyFromMeAdd (23.proto_csmsg.SC_FRIEND_SyncDiff.ApplyFromMeAddEntryRapplyFromMeAddd
applyFromMeDelete (26.proto_csmsg.SC_FRIEND_SyncDiff.ApplyFromMeDeleteEntryRapplyFromMeDeleteU
FriendUpdateEntry
key (Rkey*
value (2.proto_object.AvatarRvalue:8T
BlackUpdateEntry
key (Rkey*
value (2.proto_object.AvatarRvalue:8?
FriendDeleteEntry
key (Rkey
value (Rvalue:8>
BlackDeleteEntry
key (Rkey
value (Rvalue:8a
ApplyFromMeAddEntry
key (Rkey4
value (2.proto_object.Friend.ApplyElemRvalue:8D
ApplyFromMeDeleteEntry
key (Rkey
value (Rvalue:8"≈
SC_DUNGEON_Dync_SyncDiffI
update (21.proto_csmsg.SC_DUNGEON_Dync_SyncDiff.UpdateEntryRupdateI
delete (21.proto_csmsg.SC_DUNGEON_Dync_SyncDiff.DeleteEntryRdeleteX
UpdateEntry
key (Rkey3
value (2.proto_object.DungeonDyncElemRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8"ÿ
SC_TimingProduct_SyncUpdateDiffP
update (28.proto_csmsg.SC_TimingProduct_SyncUpdateDiff.UpdateEntryRupdateP
delete (28.proto_csmsg.SC_TimingProduct_SyncUpdateDiff.DeleteEntryRdeleteV
UpdateEntry
key (Rkey1
value (2.proto_object.TimingProductRvalue:89
DeleteEntry
key (Rkey
value (Rvalue:8"U
SC_ACTIVITYSECTORI_SyncDiff6
data (2".proto_object.ActivitySectorI.elemRdata"[
SC_ACTIVITYSECTORHero_SyncDiff9
data (2%.proto_object.ActivitySectorHero.elemRdata"d
#SC_Activity_SectorHeroLite_SyncDiff=
data (2).proto_object.ActivitySectorHeroLite.elemRdata"Y
SC_DUNGEONTOWER_SyncUpdateDiff7
update (2.proto_object.DungeonTower.ElemRupdate"V
SC_ACTIVITYSCTORII_SyncDiff7
data (2#.proto_object.ActivitySectorII.elemRdata"Y
SC_ActivityValentine_SyncDiff8
data (2$.proto_object.ActivityValentine.elemRdata"d
#SC_ACTIVITY_REFRESHDUNGEON_SyncDiff=
data (2).proto_object.ActivityRefreshDungeon.elemRdata"[
SC_ActivityUserReturn_SyncDiff9
data (2%.proto_object.ActivityUserReturn.elemRdata"º
SC_ActivityQuest_SyncDiffD
data (20.proto_csmsg.SC_ActivityQuest_SyncDiff.DataEntryRdataY
	DataEntry
key (Rkey6
value (2 .proto_object.ActivityQuest.elemRvalue:8"Q
SC_ActivityRound_SyncDiff4
data (2 .proto_object.ActivityRound.elemRdata"X
SC_ACTIVITY_Carnival_SyncDiff7
data (2#.proto_object.ActivityCarnival.elemRdata"¨
SC_Effect_SyncDiff=
diff (2).proto_csmsg.SC_Effect_SyncDiff.DiffEntryRdiffW
	DiffEntry
key (Rkey4
value (2.proto_object.EffectDiffModuleRvalue:8"H
SC_TinyGame_SyncDiff0
diff (2.proto_object.TinyGameCenterRdiff"B
SC_RECHARGE_SYNC.
stat (2.proto_object.RechargeStatRstat"\
SC_ACTIVITY_Summer2022_SyncDiff9
data (2%.proto_object.ActivitySummer2022.elemRdata"Z
SC_ACTIVITY_Halloween_SyncDiff8
data (2$.proto_object.ActivityHalloween.elemRdata"^
 SC_ACTIVITY_KeyExertion_SyncDiff:
data (2&.proto_object.ActivityKeyExertion.elemRdata"\
SC_ACTIVITY_Invitation_SyncDiff9
data (2%.proto_object.ActivityInvitation.elemRdata"X
SC_ACTIVITY_Winter23_SyncDiff7
data (2#.proto_object.ActivityWinter23.elemRdata"A
SC_FIGHT_SyncDiff,
data (2.proto_object.Fight.elemRdata"T
SC_ACTIVITY_Season_SyncDiff5
data (2!.proto_object.ActivitySeason.elemRdata"`
!SC_ACTIVITY_Carnival2023_SyncDiff;
data (2'.proto_object.ActivityCarnival2023.elemRdata"T
SC_ACTIVITY_Spring_SyncDiff5
data (2!.proto_object.ActivitySpring.elemRdata"P
SC_Activity_CARD_SyncDiff3
data (2.proto_object.ActivityCard.elemRdata"¸
!SC_ActivityHeroDivergent_SyncDiff<
data (2(.proto_object.ActivityHeroDivergent.elemRdata[
	lvRewards (2=.proto_csmsg.SC_ActivityHeroDivergent_SyncDiff.LvRewardsEntryR	lvRewards<
LvRewardsEntry
key (Rkey
value (Rvalue:8"]
SC_ActivityExploreFund_SyncDiff:
data (2&.proto_object.ActivityExploreFund.elemRdata"]
SC_ActivitySignTheater_SyncDiff:
data (2&.proto_object.ActivitySignTheater.elemRdata"€
SC_Milestone_SyncDiffF
module (2..proto_csmsg.SC_Milestone_SyncDiff.ModuleEntryRmodule@
band (2,.proto_csmsg.SC_Milestone_SyncDiff.BandEntryRband]
ModuleEntry
key (Rkey8
value (2".proto_object.Milestone.moduleElemRvalue:8Y
	BandEntry
key (Rkey6
value (2 .proto_object.Milestone.bandElemRvalue:8"^
SC_Fairy_SyncDiff'
data (2.proto_object.FairyRdata 
deleteFairy (RdeleteFairy"Z
SC_Activity_BlackHole_SyncDiff8
data (2$.proto_object.ActivityBlackHole.elemRdata"^
 SC_Activity_HardDungeon_SyncDiff:
data (2&.proto_object.ActivityHardDungeon.elemRdata"[
SC_DAILYCHALLENGE_SyncDiff=
data (2).proto_object.ActivityDailyChallenge.elemRdata"Z
SC_Activity_DrawLottery_Sync:
data (2&.proto_object.ActivityDrawLottery.elemRdata"\
SC_ACTIVITY_SteinsGate_SyncDiff9
data (2%.proto_object.ActivitySteinsGate.elemRdata"]
SC_Activity_MonsterCardSyncDiff:
data (2&.proto_object.ActivityMonsterCard.elemRdata"”
SC_Activity_General_SyncDiffM
normal (25.proto_csmsg.SC_Activity_General_SyncDiff.NormalEntryRnormalY

taskRecord (29.proto_csmsg.SC_Activity_General_SyncDiff.TaskRecordEntryR
taskRecord+
bp (2.proto_object.GeneralBpElemRbpq
exGeneralHighScore (2A.proto_csmsg.SC_Activity_General_SyncDiff.ExGeneralHighScoreEntryRexGeneralHighScorec
NormalEntry
key (Rkey>
value (2(.proto_object.ActivityGeneralNormal.elemRvalue:8=
TaskRecordEntry
key (Rkey
value (Rvalue:8E
ExGeneralHighScoreEntry
key (Rkey
value (Rvalue:8"Q
SC_ActivityOrder_SyncDiff4
data (2 .proto_object.ActivityOrder.elemRdata"P
SC_ActivityBond_SyncDiff4
data (2 .proto_object.ActivityBound.elemRdata"U
SC_ActivityAnniv24_SyncDiff6
data (2".proto_object.ActivityAnniv24.elemRdataBZproto/proto_csmsgbproto3