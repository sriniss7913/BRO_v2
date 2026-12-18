package com.example.bro.bridge

import android.content.Context
import androidx.room.Dao
import androidx.room.Database
import androidx.room.Entity
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.PrimaryKey
import androidx.room.Query
import androidx.room.Room
import androidx.room.RoomDatabase

@Entity(tableName = "bridge_turns")
data class TurnEntity(
    @PrimaryKey val turnId: String,
    val sessionId: String,
    val sourceAgent: String,
    val targetAgent: String,
    val role: String,
    val text: String,
    val createdAtMs: Long,
    val syncedToPi: Int = 0
)

@Dao
interface TurnDao {
    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insertIgnore(turn: TurnEntity)

    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insertAllIgnore(turns: List<TurnEntity>)

    @Query(
        "SELECT * FROM (" +
            "SELECT * FROM bridge_turns WHERE sessionId = :sessionId ORDER BY createdAtMs DESC LIMIT :limit" +
        ") ORDER BY createdAtMs ASC"
    )
    suspend fun getRecentTurns(sessionId: String, limit: Int = 50): List<TurnEntity>

    @Query("SELECT * FROM bridge_turns WHERE syncedToPi = 0 ORDER BY createdAtMs ASC LIMIT 100")
    suspend fun getUnsyncedTurns(): List<TurnEntity>

    @Query("UPDATE bridge_turns SET syncedToPi = 1 WHERE turnId IN (:turnIds)")
    suspend fun markSynced(turnIds: List<String>)

    @Query("UPDATE bridge_turns SET text = :text WHERE turnId = :turnId")
    suspend fun updateTurnText(turnId: String, text: String)

    @Query("DELETE FROM bridge_turns WHERE sessionId = :sessionId")
    suspend fun deleteSessionTurns(sessionId: String)

    @Query(
        """
        DELETE FROM bridge_turns
        WHERE sessionId = :sessionId
          AND syncedToPi = 1
          AND turnId NOT IN (
              SELECT turnId FROM bridge_turns
              WHERE sessionId = :sessionId
              ORDER BY createdAtMs DESC
              LIMIT :keepCount
          )
        """
    )
    suspend fun pruneSyncedTurns(sessionId: String, keepCount: Int = 200)
}

@Database(
    entities = [TurnEntity::class],
    version = 1,
    exportSchema = false
)
abstract class BridgeDatabase : RoomDatabase() {
    abstract fun turnDao(): TurnDao

    companion object {
        @Volatile
        private var instance: BridgeDatabase? = null

        fun get(context: Context): BridgeDatabase =
            instance ?: synchronized(this) {
                instance ?: Room.databaseBuilder(
                    context.applicationContext,
                    BridgeDatabase::class.java,
                    "bro_bridge_turns.db"
                ).build().also { instance = it }
            }
    }
}
