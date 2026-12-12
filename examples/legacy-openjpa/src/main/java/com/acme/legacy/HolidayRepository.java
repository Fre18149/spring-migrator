package com.acme.legacy;

import java.util.Date;
import java.util.List;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;

public interface HolidayRepository extends JpaRepository<Holiday, Long> {
    List<Holiday> findByObservedBefore(Date day);

    @Query("select h from Holiday h where h.observed = :day and h.weight = :weight")
    List<Holiday> onDay(@Param("day") Date day, @Param("weight") Long weight);

    @Query("select avg(h.weight) from Holiday h")
    Integer averageWeight();
}
